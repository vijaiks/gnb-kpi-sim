"""Score an energy-saving run against its counterfactual (docs/rapps.md, criteria S1-S5).

    python -m scoring.energy_saving --context kind-dev --run-id es-dev --baseline p4-90d \
        [--label development] [--json score.json]
    make score-es RUN_ID=es-dev BASELINE=p4-90d

The counterfactual is the same seed and config without the rApp (`--baseline`), compared over
the scored run's span. Aggregates come from ClickHouse (queries below, run in the ClickHouse
pod; the password stays there); the criteria are pure functions of them (`evaluate`).

Nights are [20:00, 08:00) in the run's time zone, named by their start date.
- S1 energy saved: sum PEE.Energy, (baseline - run) / baseline, per night and in total.
- S2 traffic lost: sum DRB.PdcpSduVolumeDL + UL over NRCellCU, (baseline - run) / baseline,
  in total (< 0.1 %); per night reported.
- S3 neighbour PRB: every cell and 15-minute period in which a same-carrier neighbour slept:
  dl_prb_util of the run <= 70 %, or <= baseline + 1 pp where the baseline is above 70 %.
- S4 / S5: total_drb_accessibility and ho_success_rate per gNB and night: a drop
  (baseline - run) <= max(0.2 pp, 3 sigma), sigma = 100 sqrt(p (1 - p) (1/n_b + 1/n_r)).
  One-sided: a rise never fails. A gNB-night where a labelled fault (any type) is active on a
  cell while it sleeps is excluded: the sleep hides the fault's effect (precedence (a),
  docs/faults.md), so the baseline has the fault and the run does not. The report lists the
  excluded gNB-nights with the cells and faults, and the expected false-failure rate.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from statistics import NormalDist
from typing import Any

PRB_CEILING = 70.0
PRB_OVER_BASELINE = 1.0
LOST_MAX_PCT = 0.1
TOL_FLOOR_PP = 0.2
TOL_SIGMAS = 3.0

Query = Callable[[str, dict[str, str]], list[dict[str, Any]]]

NIGHT = """if(toHour(toTimeZone(begin_time, {tz:String})) >= 20
       OR toHour(toTimeZone(begin_time, {tz:String})) < 8,
       toString(toDate(toTimeZone(begin_time, {tz:String}) - INTERVAL 8 HOUR)), '')"""
WINDOW = """begin_time >= parseDateTime64BestEffort({from:String}, 0, 'UTC')
    AND begin_time < parseDateTime64BestEffort({to:String}, 0, 'UTC')"""

Q_RUN = """SELECT run_id, toString(start_utc) AS start_utc, days, status
FROM default.sim_runs FINAL WHERE run_id IN ({run:String}, {base:String})"""

Q_TZ = """SELECT any(timezone) AS tz FROM default.topology FINAL
WHERE run_id = {run:String} AND timezone != ''"""

Q_ENERGY = f"""SELECT run_id, gnb_id, {NIGHT} AS night, sum(counters['PEE.Energy']) AS kwh
FROM default.pm_1m FINAL
WHERE run_id IN ({{run:String}}, {{base:String}}) AND meas_obj_class = 'PEE' AND {WINDOW}
GROUP BY run_id, gnb_id, night ORDER BY run_id, gnb_id, night"""

CU_SUMS = {
    "vol": "counters['DRB.PdcpSduVolumeDL'] + counters['DRB.PdcpSduVolumeUL']",
    "rrc_att": "counters['RRC.ConnEstabAtt']",
    "rrc_succ": "counters['RRC.ConnEstabSucc']",
    "ue_att": "counters['UECNTX.ConnEstabAtt']",
    "ue_succ": "counters['UECNTX.ConnEstabSucc']",
    "drb_att": "counters['DRB.EstabAtt']",
    "drb_succ": "counters['DRB.EstabSucc']",
    "ho_req": "counters['MM.HoExeIntraReq'] + counters['MM.HoExeInterReq']",
    "ho_succ": "counters['MM.HoExeIntraSucc'] + counters['MM.HoExeInterSucc']",
}
Q_CU = (
    f"SELECT run_id, gnb_id, {NIGHT} AS night, "
    + ", ".join(f"sum({e}) AS {k}" for k, e in CU_SUMS.items())
    + f"""
FROM default.pm_1m FINAL
WHERE run_id IN ({{run:String}}, {{base:String}}) AND meas_obj_class = 'NRCellCU' AND {WINDOW}
GROUP BY run_id, gnb_id, night ORDER BY run_id, gnb_id, night"""
)

Q_SLEEP = f"""SELECT {NIGHT} AS night, count() AS sleep_minutes, uniqExact(cell_id) AS cells
FROM default.pm_1m FINAL
WHERE run_id = {{run:String}} AND meas_obj_class = 'NRCellDU'
  AND vendor_ext['VS.EsSleepTime'] > 0 AND {WINDOW}
GROUP BY night ORDER BY night"""

Q_HIDDEN = f"""SELECT h.gnb_id AS gnb_id, h.night AS night, h.cell_id AS cell_id,
       h.fault_id AS fault_id, f.type AS type, h.minutes AS minutes
FROM (
    SELECT gnb_id, {NIGHT} AS night, cell_id, arrayJoin(active_faults) AS fault_id,
           count() AS minutes
    FROM default.pm_1m FINAL
    WHERE run_id = {{run:String}} AND meas_obj_class = 'NRCellDU'
      AND vendor_ext['VS.EsSleepTime'] > 0 AND notEmpty(active_faults) AND {WINDOW}
    GROUP BY gnb_id, night, cell_id, fault_id) AS h
LEFT JOIN (
    SELECT fault_id, any(type) AS type FROM default.ran_events FINAL
    WHERE run_id = {{run:String}} GROUP BY fault_id) AS f ON f.fault_id = h.fault_id
ORDER BY gnb_id, night, cell_id, fault_id"""

Q_PRB = f"""WITH
cells AS (
    SELECT cell_id, carrier, neighbour_cell_ids FROM default.topology FINAL
    WHERE run_id = {{run:String}} AND meas_obj_class = 'NRCellDU'),
asleep AS (
    SELECT DISTINCT cell_id, toStartOfFifteenMinutes(begin_time) AS b
    FROM default.pm_1m FINAL
    WHERE run_id = {{run:String}} AND meas_obj_class = 'NRCellDU'
      AND vendor_ext['VS.EsSleepTime'] > 0 AND {WINDOW}),
pairs AS (
    SELECT s.cell_id AS sleeper, n AS absorber
    FROM cells AS s ARRAY JOIN s.neighbour_cell_ids AS n
    INNER JOIN cells AS a ON a.cell_id = n
    WHERE a.carrier = s.carrier),
targets AS (
    SELECT DISTINCT p.absorber AS cell_id, z.b AS b
    FROM asleep AS z INNER JOIN pairs AS p ON p.sleeper = z.cell_id),
util AS (
    SELECT run_id, cell_id, toStartOfFifteenMinutes(begin_time) AS b,
           sum(counters['RRU.PrbUsedDl']) / nullIf(sum(counters['RRU.PrbAvailDl']), 0) * 100 AS u
    FROM default.pm_1m FINAL
    WHERE run_id IN ({{run:String}}, {{base:String}}) AND meas_obj_class = 'NRCellDU' AND {WINDOW}
      AND (cell_id, toStartOfFifteenMinutes(begin_time)) IN (SELECT cell_id, b FROM targets)
    GROUP BY run_id, cell_id, b)
SELECT t.cell_id AS cell_id, toString(t.b) AS bucket,
       anyIf(u.u, u.run_id = {{run:String}}) AS util_run,
       anyIf(u.u, u.run_id = {{base:String}}) AS util_base
FROM targets AS t LEFT JOIN util AS u ON u.cell_id = t.cell_id AND u.b = t.b
GROUP BY t.cell_id, t.b ORDER BY t.b, t.cell_id"""


# -- criteria -------------------------------------------------------------------------------
def pct(part: float, whole: float) -> float | None:
    return None if whole == 0 else 100.0 * part / whole


def accessibility(c: dict[str, float]) -> tuple[float | None, float]:
    """(total_drb_accessibility %, attempts n = RRC.ConnEstabAtt)."""
    if not (c["rrc_att"] and c["ue_att"] and c["drb_att"]):
        return None, c["rrc_att"]
    v = c["rrc_succ"] / c["rrc_att"] * c["ue_succ"] / c["ue_att"] * c["drb_succ"] / c["drb_att"]
    return 100.0 * v, c["rrc_att"]


def ho_success(c: dict[str, float]) -> tuple[float | None, float]:
    return (None if not c["ho_req"] else 100.0 * c["ho_succ"] / c["ho_req"]), c["ho_req"]


def tolerance_pp(p_b: float, n_b: float, p_r: float, n_r: float) -> float:
    """max(0.2 pp, 3 sigma) of the difference of two rates (in %)."""
    p = (p_b * n_b + p_r * n_r) / (n_b + n_r) / 100.0
    sigma = 100.0 * math.sqrt(max(p * (1 - p), 0.0) * (1 / n_b + 1 / n_r))
    return max(TOL_FLOOR_PP, TOL_SIGMAS * sigma)


@dataclass
class Compare:
    gnb_id: int
    night: str
    baseline: float | None
    run: float | None
    delta_pp: float | None
    tolerance_pp: float | None
    ok: bool
    excluded: str | None = None  # why this gNB-night is not tested (a fault hidden by sleep)


@dataclass
class Report:
    run_id: str
    baseline_id: str
    label: str
    nights: list[dict[str, Any]]
    energy_total_kwh_baseline: float
    energy_total_kwh_run: float
    energy_saved_pct_total: float | None
    volume_lost_pct_total: float | None
    s2_pass: bool
    prb_periods: int
    prb_max_run: float | None
    prb_violations: list[dict[str, Any]]
    s3_pass: bool
    accessibility: list[Compare]
    s4_pass: bool
    handover: list[Compare]
    s5_pass: bool
    sleep_minutes: int
    excluded: list[dict[str, Any]] = field(default_factory=list)  # gNB-nights not in S4 / S5
    false_failure_rate: dict[str, float] = field(default_factory=dict)  # S4 / S5, at most
    passed: bool = field(init=False)

    def __post_init__(self) -> None:
        self.passed = self.s2_pass and self.s3_pass and self.s4_pass and self.s5_pass


def _by(rows: list[dict[str, Any]], run: str, base: str, key: Callable) -> dict:
    out: dict[Any, dict[str, Any]] = {}
    for r in rows:
        side = "run" if r["run_id"] == run else "base" if r["run_id"] == base else None
        if side:
            out.setdefault(key(r), {})[side] = r
    return out


def _compare(cu: dict, kpi: Callable, excluded: dict[tuple[int, str], str]) -> list[Compare]:
    """One-sided: only a drop larger than the tolerance fails. Excluded gNB-nights pass and
    carry the reason."""
    out = []
    for (gnb, night), sides in sorted(cu.items()):
        if not night or "run" not in sides or "base" not in sides:
            continue
        why = excluded.get((gnb, night))
        (pb, nb), (pr, nr) = kpi(sides["base"]), kpi(sides["run"])
        if pb is None or pr is None:
            out.append(Compare(gnb, night, pb, pr, None, None, True, why))
            continue
        tol = tolerance_pp(pb, nb, pr, nr)
        d = pr - pb
        r4 = (round(pb, 4), round(pr, 4), round(d, 4), round(tol, 4))
        out.append(Compare(gnb, night, *r4, why is not None or d >= -tol, why))
    return out


def tested(cs: list[Compare]) -> list[Compare]:
    return [c for c in cs if c.excluded is None and c.delta_pp is not None]


def false_failure_rate(n: int) -> float:
    """Chance that at least one of n gNB-nights fails by noise alone, one-sided at
    TOL_SIGMAS (an upper bound: where the 0.2 pp floor is wider than 3 sigma it is lower)."""
    return 1.0 - (1.0 - NormalDist().cdf(-TOL_SIGMAS)) ** n


def excluded_nights(hidden: list[dict[str, Any]]) -> tuple[dict, list[dict[str, Any]]]:
    """gNB-nights where a labelled fault was active on a sleeping cell, with the reason."""
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for h in hidden:
        if h["night"]:
            groups.setdefault((int(h["gnb_id"]), h["night"]), []).append(h)
    why, rows = {}, []
    for (gnb, night), hs in sorted(groups.items()):
        parts = [
            f"{h['type'] or 'fault'} {h['fault_id']} on {h['cell_id']} ({int(h['minutes'])} min)"
            for h in hs
        ]
        why[(gnb, night)] = "fault hidden by sleep: " + "; ".join(parts)
        rows.append(
            {
                "gnb_id": gnb,
                "night": night,
                "faults": [
                    {k: h[k] for k in ("cell_id", "fault_id", "type", "minutes")} for h in hs
                ],
            }
        )
    return why, rows


def evaluate(
    run: str,
    base: str,
    label: str,
    energy: list[dict[str, Any]],
    cu: list[dict[str, Any]],
    prb: list[dict[str, Any]],
    sleep: list[dict[str, Any]],
    hidden: list[dict[str, Any]] | None = None,
) -> Report:
    # S1: energy, per night (all gNBs) and in total
    e: dict[str, dict[str, float]] = {}
    for r in energy:
        side = "run" if r["run_id"] == run else "base"
        n = e.setdefault(r["night"], {"run": 0.0, "base": 0.0})
        n[side] += float(r["kwh"])
    v: dict[str, dict[str, float]] = {}
    for r in cu:
        side = "run" if r["run_id"] == run else "base"
        n = v.setdefault(r["night"], {"run": 0.0, "base": 0.0})
        n[side] += float(r["vol"])
    sl = {r["night"]: r for r in sleep}
    nights = []
    for night in sorted(k for k in e if k):
        en, vo = e[night], v.get(night, {"run": 0.0, "base": 0.0})
        saved = pct(en["base"] - en["run"], en["base"])
        lost = pct(vo["base"] - vo["run"], vo["base"])
        nights.append(
            {
                "night": night,
                "energy_kwh_baseline": round(en["base"], 3),
                "energy_kwh_run": round(en["run"], 3),
                "energy_saved_pct": None if saved is None else round(saved, 3),
                "volume_lost_pct": None if lost is None else round(lost, 4),
                "sleep_minutes": int(sl.get(night, {}).get("sleep_minutes", 0)),
                "cells_slept": int(sl.get(night, {}).get("cells", 0)),
            }
        )
    tot_b = sum(x["base"] for x in e.values())
    tot_r = sum(x["run"] for x in e.values())
    vol_b = sum(x["base"] for x in v.values())
    vol_r = sum(x["run"] for x in v.values())
    lost_total = pct(vol_b - vol_r, vol_b)
    # S3: neighbour PRB
    violations = []
    runs = [float(r["util_run"]) for r in prb if r["util_run"] is not None]
    for r in prb:
        ur, ub = r["util_run"], r["util_base"]
        if ur is None:
            continue  # no PRBs available with the rApp (asleep or out of service)
        ur = float(ur)
        limit = PRB_CEILING if ub is None else max(PRB_CEILING, float(ub) + PRB_OVER_BASELINE)
        if ur > limit:
            violations.append(r)
    # S4 / S5 per gNB and night
    cu_by = _by(cu, run, base, lambda r: (int(r["gnb_id"]), r["night"]))
    cu_by = {
        k: {side: {c: float(x[c]) for c in CU_SUMS} for side, x in d.items()}
        for k, d in cu_by.items()
    }
    why, excluded = excluded_nights(hidden or [])
    acc = _compare(cu_by, accessibility, why)
    ho = _compare(cu_by, ho_success, why)
    return Report(
        run_id=run,
        baseline_id=base,
        label=label,
        nights=nights,
        energy_total_kwh_baseline=round(tot_b, 3),
        energy_total_kwh_run=round(tot_r, 3),
        energy_saved_pct_total=None if not tot_b else round(pct(tot_b - tot_r, tot_b) or 0.0, 3),
        volume_lost_pct_total=None if lost_total is None else round(lost_total, 4),
        s2_pass=lost_total is not None and lost_total < LOST_MAX_PCT,
        prb_periods=len(prb),
        prb_max_run=round(max(runs), 2) if runs else None,
        prb_violations=violations,
        s3_pass=not violations,
        accessibility=acc,
        s4_pass=all(c.ok for c in acc),
        handover=ho,
        s5_pass=all(c.ok for c in ho),
        sleep_minutes=sum(int(r["sleep_minutes"]) for r in sleep),
        excluded=excluded,
        false_failure_rate={
            "S4": round(false_failure_rate(len(tested(acc))), 4),
            "S5": round(false_failure_rate(len(tested(ho))), 4),
        },
    )


# -- report ---------------------------------------------------------------------------------
def _f(v: Any, nd: int = 2) -> str:
    return "–" if v is None else f"{v:.{nd}f}" if isinstance(v, float) else str(v)


def markdown(r: Report) -> str:
    def ok(b: bool) -> str:
        return "pass" if b else "**FAIL**"

    def worst(cs: list[Compare]) -> Compare:  # the largest drop relative to its tolerance
        return max(cs, key=lambda c: -(c.delta_pp or 0) - (c.tolerance_pp or 0))

    out = [
        f"## Energy-saving score: {r.run_id} vs {r.baseline_id} ({r.label})",
        "",
        "| # | Criterion | Result | Pass |",
        "|---|---|---|---|",
        f"| S1 | Energy saved | {_f(r.energy_saved_pct_total)} % of gNB energy "
        f"({_f(r.energy_total_kwh_baseline - r.energy_total_kwh_run, 1)} kWh of "
        f"{_f(r.energy_total_kwh_baseline, 1)}) | reported |",
        f"| S2 | Traffic lost | {_f(r.volume_lost_pct_total, 4)} % of PDCP volume (< 0.1 %) | "
        f"{ok(r.s2_pass)} |",
        f"| S3 | Neighbour PRB | {len(r.prb_violations)} of {r.prb_periods} neighbour "
        f"periods above the ceiling; max {_f(r.prb_max_run)} % (≤ 70 %) | {ok(r.s3_pass)} |",
    ]
    for name, key, cs, passed in (
        ("S4 | Accessibility", "S4", r.accessibility, r.s4_pass),
        ("S5 | Handover success", "S5", r.handover, r.s5_pass),
    ):
        t = tested(cs)
        bad = sum(not c.ok for c in t)
        w = worst(t) if t else None
        detail = (
            f"{bad} of {len(t)} gNB-nights with a drop beyond tolerance ({len(cs) - len(t)} "
            f"excluded); largest drop {_f(-(w.delta_pp or 0), 3)} pp (tolerance "
            f"{_f(w.tolerance_pp, 3)} pp, gNB {w.gnb_id}, night {w.night}); false-failure "
            f"chance ≤ {100 * r.false_failure_rate.get(key, 0.0):.1f} %"
            if w
            else "no data"
        )
        out.append(f"| {name} | {detail} | {ok(passed)} |")
    out += [
        "",
        "| Night | Energy saved | kWh saved | Sleep minutes | Cells slept | PDCP volume lost |",
        "|---|---|---|---|---|---|",
    ]
    for n in r.nights:
        out.append(
            f"| {n['night']} | {_f(n['energy_saved_pct'])} % | "
            f"{_f(n['energy_kwh_baseline'] - n['energy_kwh_run'], 1)} | {n['sleep_minutes']} | "
            f"{n['cells_slept']} | {_f(n['volume_lost_pct'], 4)} % |"
        )
    out += ["", f"Excluded from S4 / S5: {len(r.excluded)} gNB-night(s)."]
    for c in r.handover:
        if c.excluded:
            d = _f(c.delta_pp, 3)
            out.append(f"- gNB {c.gnb_id}, night {c.night} (HO Δ {d} pp): {c.excluded}")
    out += ["", f"Overall: {'PASS' if r.passed else 'FAIL'} (S2–S5)."]
    return "\n".join(out) + "\n"


# -- ClickHouse -----------------------------------------------------------------------------
def kubectl_query(context: str, namespace: str = "data") -> Query:
    """Run a query in the ClickHouse pod (credentials from the pod's environment)."""

    def q(sql: str, params: dict[str, str]) -> list[dict[str, Any]]:
        args = [f"--param_{k}={v}" for k, v in params.items()]
        cmd = [
            "kubectl", "--context", context, "-n", namespace, "exec", "-i", "clickhouse-0", "--",
            "sh", "-c",
            'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" '
            '"$@"', "_", *args, "--output_format_json_quote_64bit_integers=0",
        ]  # fmt: skip
        res = subprocess.run(
            cmd, input=sql + "\nFORMAT JSONEachRow", text=True, capture_output=True, check=False
        )
        if res.returncode != 0:
            raise RuntimeError(f"ClickHouse query failed: {res.stderr.strip()[:500]}")
        return [json.loads(x) for x in res.stdout.splitlines() if x.strip()]

    return q


def load(query: Query, run: str, base: str) -> dict[str, list[dict[str, Any]]]:
    runs = {r["run_id"]: r for r in query(Q_RUN, {"run": run, "base": base})}
    for rid in (run, base):
        if rid not in runs:
            raise SystemExit(f"unknown run {rid!r}")
    start = datetime.fromisoformat(runs[run]["start_utc"].replace(" ", "T"))
    if runs[base]["start_utc"] != runs[run]["start_utc"]:
        raise SystemExit(f"{run} and {base} start at different times: not a counterfactual")
    end = start + timedelta(days=float(runs[run]["days"]))
    tz_rows = query(Q_TZ, {"run": run})
    tz = tz_rows[0]["tz"] if tz_rows and tz_rows[0]["tz"] else "UTC"
    p = {"run": run, "base": base, "tz": tz, "from": start.isoformat(), "to": end.isoformat()}
    return {
        "energy": query(Q_ENERGY, p),
        "cu": query(Q_CU, p),
        "prb": query(Q_PRB, p),
        "sleep": query(Q_SLEEP, p),
        "hidden": query(Q_HIDDEN, p),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score an energy-saving run (criteria S1-S5)")
    ap.add_argument("--context", default="kind-dev", help="kube context of the dev cluster")
    ap.add_argument("--namespace", default="data")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--baseline", required=True, help="the same seed without the rApp")
    ap.add_argument("--label", default="development")
    ap.add_argument("--json", help="also write the report as JSON to this file")
    a = ap.parse_args(argv)
    data = load(kubectl_query(a.context, a.namespace), a.run_id, a.baseline)
    rep = evaluate(a.run_id, a.baseline, a.label, **data)
    print(markdown(rep))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(rep), indent=2) + "\n")
    return 0 if rep.passed else 2


if __name__ == "__main__":
    sys.exit(main())
