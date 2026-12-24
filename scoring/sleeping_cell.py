"""Score the sleeping-cell rApp's alerts against the sleeping_cell fault labels of a run.

    python -m scoring.sleeping_cell --api http://localhost:8080 --run-id p4-90d \
        [--label development] [--json score.json]
    make score-rapp RUN_ID=p4-90d          # in the data API pod

Inputs, all from the data API: the run (/v1/runs), its cells (/v1/topology), the labels
(/v1/faults, type sleeping_cell) and the rApp's alerts (/v1/actions, rapp_id sleeping-cell).

Definitions
- A `detected` alert is *true* when a sleeping_cell fault on the same NRCellDU is active at its
  data_time (start <= data_time < end); else it is a false alarm. A fault matched by several
  alerts (its silence was interrupted) is detected once; the extra true alerts are duplicates.
- Each episode has one `detected` alert, of confidence suspected or confirmed. Levels score
  the confirmed alerts, the suspected alerts, and all of them (`any`), each on its own.
  Precision = true alerts / alerts; recall = detected faults / faults; F1 from the two.
- False alarms per 1,000 cell-days = false alarms / (NRCellDU cells x run days) x 1000.
- Detection delay = data_time of the fault's first matching alert - fault start (minutes;
  at least K - 1 with K silent minutes to detect).
- Clearing delay = data_time of the `cleared` alert of the fault's last matching episode -
  fault end (minutes; negative = cleared before the fault ended). Episodes still open at the
  end of the run are counted, not timed.
Percentiles: numpy linear interpolation.
- Masked minutes: a cell in energy-saving sleep (an applied cell_sleep until the applied
  cell_wake, from the simulator's control_result records; ASSUMPTIONS.md A3) is silent by
  design, so its minutes are not scored. A fault that is masked in every minute is not counted;
  a partly masked fault starts, for the detection delay, at its first unmasked minute; an alert
  whose data_time is masked is ignored (neither true nor false). The report counts both.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from rapps.common.client import ALLOWED_PREFIXES, PAGE_LIMIT, DataApiClient, iso, parse_time

RAPP_ID = "sleeping-cell"
WINDOW = timedelta(days=31)


class EvaluationClient(DataApiClient):
    """The data API client plus the fault labels: for scoring only, never for rApps."""

    allowed = (*ALLOWED_PREFIXES, "/v1/faults")

    def faults(
        self, run_id: str, start: datetime, end: datetime, **filters: Any
    ) -> Iterator[dict[str, Any]]:
        params = {"run_id": run_id, "from": iso(start), "to": iso(end), "limit": PAGE_LIMIT}
        return self._pages("/v1/faults", {**params, **filters})


@dataclass(frozen=True)
class Fault:
    fault_id: str
    dn: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Alert:
    action_type: str
    dn: str
    episode_id: str
    episode_start: datetime
    data_time: datetime
    confidence: str


def stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "median": None, "p90": None, "max": None}
    a = np.asarray(values, dtype=float)
    return {
        "n": len(values),
        "median": round(float(np.median(a)), 1),
        "p90": round(float(np.percentile(a, 90)), 1),
        "max": round(float(a.max()), 1),
    }


def minutes(d: timedelta) -> float:
    return d.total_seconds() / 60


LEVELS = ("confirmed", "suspected", "any")


@dataclass
class LevelScore:
    level: str
    alerts: int
    true_alerts: int
    duplicates: int
    false_alarms: int
    faults: int
    detected: int
    precision: float | None
    recall: float | None
    f1: float | None
    false_alarms_per_1000_cell_days: float
    detection_delay_min: dict[str, Any]
    clearing_delay_min: dict[str, Any]
    not_cleared: int
    missed: list[str] = field(default_factory=list)


Masks = dict[str, list[tuple[datetime, datetime]]]  # NRCellDU DN -> energy-saving sleep spans


def masked(masks: Masks, dn: str, t: datetime) -> bool:
    return any(lo <= t < hi for lo, hi in masks.get(dn, ()))


def unmasked_start(f: Fault, masks: Masks) -> datetime | None:
    """The fault's first minute outside every sleep span; None if it is masked throughout."""
    t = f.start
    spans = sorted(masks.get(f.dn, ()))
    for lo, hi in spans:
        if lo <= t < hi:
            t = hi
    return t if t < f.end else None


def apply_masks(
    faults: list[Fault], alerts: list[Alert], masks: Masks
) -> tuple[list[Fault], list[Alert], int, int]:
    """(faults with their unmasked start, alerts outside sleep, masked faults, masked alerts)."""
    kept, masked_faults = [], 0
    for f in faults:
        start = unmasked_start(f, masks)
        if start is None:
            masked_faults += 1
        else:
            kept.append(Fault(f.fault_id, f.dn, start, f.end))
    keep_alerts = [
        a
        for a in alerts
        if a.action_type != "sleeping_cell.detected" or not masked(masks, a.dn, a.data_time)
    ]
    return kept, keep_alerts, masked_faults, len(alerts) - len(keep_alerts)


def match(alert: Alert, by_dn: dict[str, list[Fault]]) -> Fault | None:
    """The fault active on the alert's cell at its data_time (the earliest if several)."""
    hits = [f for f in by_dn.get(alert.dn, []) if f.start <= alert.data_time < f.end]
    return min(hits, key=lambda f: (f.start, f.fault_id)) if hits else None


def score_level(
    level: str, faults: list[Fault], alerts: list[Alert], cell_days: float
) -> LevelScore:
    """Score the `detected` alerts of one confidence (or of any) against the faults."""
    by_dn: dict[str, list[Fault]] = {}
    for f in faults:
        by_dn.setdefault(f.dn, []).append(f)
    detected = sorted(
        (
            a
            for a in alerts
            if a.action_type == "sleeping_cell.detected"
            and (level == "any" or a.confidence == level)
        ),
        key=lambda a: (a.data_time, a.dn),
    )
    cleared = {a.episode_id: a for a in alerts if a.action_type == "sleeping_cell.cleared"}
    first: dict[str, Alert] = {}
    last: dict[str, Alert] = {}
    false_alarms = 0
    for a in detected:
        f = match(a, by_dn)
        if f is None:
            false_alarms += 1
        else:
            first.setdefault(f.fault_id, a)
            last[f.fault_id] = a
    true_alerts = len(detected) - false_alarms
    fmap = {f.fault_id: f for f in faults}
    clear_delays, not_cleared = [], 0
    for fid, a in last.items():
        c = cleared.get(a.episode_id)
        if c is None:
            not_cleared += 1
        else:
            clear_delays.append(minutes(c.data_time - fmap[fid].end))
    precision = true_alerts / len(detected) if detected else None
    recall = len(first) / len(faults) if faults else None
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision and recall
        else (0.0 if precision is not None and recall is not None else None)
    )
    return LevelScore(
        level=level,
        alerts=len(detected),
        true_alerts=true_alerts,
        duplicates=true_alerts - len(first),
        false_alarms=false_alarms,
        faults=len(faults),
        detected=len(first),
        precision=None if precision is None else round(precision, 4),
        recall=None if recall is None else round(recall, 4),
        f1=None if f1 is None else round(f1, 4),
        false_alarms_per_1000_cell_days=round(1000 * false_alarms / cell_days, 2),
        detection_delay_min=stats([minutes(a.data_time - fmap[i].start) for i, a in first.items()]),
        clearing_delay_min=stats(clear_delays),
        not_cleared=not_cleared,
        missed=sorted(f.fault_id for f in faults if f.fault_id not in first),
    )


@dataclass
class Report:
    run_id: str
    label: str
    rapp_version: str | None
    days: float
    cells: int
    cell_days: float
    levels: list[LevelScore]
    masked_faults: int = 0  # sleeping_cell faults hidden by energy-saving sleep throughout
    masked_alerts: int = 0  # detected alerts raised while the cell was in energy-saving sleep


def score(
    run_id: str,
    label: str,
    faults: list[Fault],
    alerts: list[Alert],
    cells: int,
    days: float,
    rapp_version: str | None = None,
    masks: Masks | None = None,
) -> Report:
    cell_days = cells * days
    faults, alerts, m_faults, m_alerts = apply_masks(faults, alerts, masks or {})
    levels = [score_level(lv, faults, alerts, cell_days) for lv in LEVELS]
    return Report(run_id, label, rapp_version, days, cells, cell_days, levels, m_faults, m_alerts)


# -- reading the run ------------------------------------------------------------------------
def windows(start: datetime, end: datetime):
    t = start
    while t < end:
        yield t, min(t + WINDOW, end)
        t += WINDOW


def load(
    client: EvaluationClient, run_id: str, rapp_version: str | None = None
) -> tuple[list[Fault], list[Alert], int, float, str | None]:
    """Faults, alerts of one rApp version, NRCellDU count, days and that version. Without
    rapp_version, the run must hold alerts of one version only (else SystemExit)."""
    run = client.run(run_id)
    start = parse_time(run["start_utc"])
    days = float(run["days"])
    end = start + timedelta(days=days)
    du = {r["dn"] for r in client.topology(run_id, "NRCellDU")}
    faults: dict[str, Fault] = {}
    alerts: dict[tuple[str, str], Alert] = {}
    versions: set[str] = set()
    for a, b in windows(start, end):
        for f in client.faults(run_id, a, b, type="sleeping_cell"):
            if f["label_status"] == "no_start":
                continue
            f_end = f["end_time"] or f["planned_end"]
            dns = [d for d in f["target_dns"] if d in du]
            for dn in dns:
                faults[f"{f['fault_id']}|{dn}"] = Fault(
                    f["fault_id"] if len(dns) == 1 else f"{f['fault_id']}|{dn}",
                    dn,
                    parse_time(f["start_time"]),
                    min(parse_time(f_end), end) if f_end else end,
                )
        for r in client.actions(
            run_id, a, b, rapp_id=RAPP_ID, rapp_version=rapp_version, record_type="alert"
        ):
            versions.add(r["rapp_version"])
            alerts[(r["action_id"], r["record_type"])] = Alert(
                r["action_type"],
                r["target_dn"],
                r["episode_id"],
                parse_time(r["episode_start"]),
                parse_time(r["data_time"]),
                r["confidence"],
            )
    if len(versions) > 1:
        raise SystemExit(
            f"{run_id} has {RAPP_ID} alerts of versions {', '.join(sorted(versions))}: "
            "choose one with --rapp-version"
        )
    version = rapp_version or (next(iter(versions)) if versions else None)
    return list(faults.values()), list(alerts.values()), len(du), days, version


def load_masks(client: EvaluationClient, run_id: str) -> Masks:
    """Energy-saving sleep spans per NRCellDU DN from the run's applied control results."""
    run = client.run(run_id)
    start = parse_time(run["start_utc"])
    end = start + timedelta(days=float(run["days"]))
    changes: dict[str, list[tuple[datetime, str]]] = {}
    seen: set[str] = set()
    for a, b in windows(start, end):
        for r in client.actions(run_id, a, b, record_type="control_result"):
            if r["status"] != "applied" or r["action_id"] in seen:
                continue
            seen.add(r["action_id"])
            changes.setdefault(r["target_dn"], []).append(
                (parse_time(r["effective_rop"]), r["action_type"])
            )
    masks: Masks = {}
    for dn, ch in changes.items():
        since: datetime | None = None
        for t, kind in sorted(ch):
            if kind == "cell_sleep" and since is None:
                since = t
            elif kind == "cell_wake" and since is not None:
                masks.setdefault(dn, []).append((since, t))
                since = None
        if since is not None:
            masks.setdefault(dn, []).append((since, end))
    return masks


# -- report ---------------------------------------------------------------------------------
def _fmt(v: Any) -> str:
    if v is None:
        return "–"
    return f"{v:g}" if isinstance(v, float) else str(v)


def markdown(r: Report) -> str:
    out = [
        f"## Sleeping-cell rApp score: {r.run_id} ({r.label}"
        + (f", rApp {r.rapp_version})" if r.rapp_version else ")"),
        "",
        f"{r.cells} cells x {r.days:g} days = {r.cell_days:g} cell-days; "
        f"{r.levels[0].faults} sleeping_cell faults. Each level scores the `detected` alerts "
        "of that confidence (`any`: all of them).",
        "",
        "| Level | Alerts | True | Duplicates | False | Precision | Recall | F1 | "
        "False / 1,000 cell-days | Faults detected |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in r.levels:
        out.append(
            f"| {s.level} | {s.alerts} | {s.true_alerts} | {s.duplicates} | {s.false_alarms} | "
            f"{_fmt(s.precision)} | {_fmt(s.recall)} | {_fmt(s.f1)} | "
            f"{s.false_alarms_per_1000_cell_days} | {s.detected}/{s.faults} |"
        )
    out += [
        "",
        "Delays in minutes, median / p90 / max. Detection: first true alert − fault start. "
        "Clearing: `cleared` of the last true episode − fault end (negative: before the end).",
        "",
        "| Level | Detection delay | Clearing delay | Not cleared at run end |",
        "|---|---|---|---|",
    ]
    for s in r.levels:
        dd, cd = s.detection_delay_min, s.clearing_delay_min
        out.append(
            f"| {s.level} | {_fmt(dd['median'])} / {_fmt(dd['p90'])} / {_fmt(dd['max'])} | "
            f"{_fmt(cd['median'])} / {_fmt(cd['p90'])} / {_fmt(cd['max'])} | {s.not_cleared} |"
        )
    missed = r.levels[-1].missed
    out += ["", f"Missed by every alert: {', '.join(missed) if missed else 'none'}."]
    if r.masked_faults or r.masked_alerts:
        out.append(
            f"Not scored (energy-saving sleep): {r.masked_faults} faults masked throughout, "
            f"{r.masked_alerts} detected alerts on sleeping cells."
        )
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Score the sleeping-cell rApp against the labels")
    p.add_argument("--api", default="http://localhost:8080")
    p.add_argument("--run-id", required=True)
    p.add_argument("--label", default="development", help="e.g. development or blind")
    p.add_argument("--rapp-version", help="score this rApp version (needed if the run has several)")
    p.add_argument("--json", help="also write the report as JSON to this file ('-': stdout)")
    a = p.parse_args(argv)
    client = EvaluationClient(a.api)
    try:
        faults, alerts, cells, days, version = load(client, a.run_id, a.rapp_version)
        masks = load_masks(client, a.run_id)
    finally:
        client.close()
    if not alerts:
        print(f"no {RAPP_ID} alerts for {a.run_id}: run make rapp-sleeping-cell", file=sys.stderr)
        return 1
    rep = score(a.run_id, a.label, faults, alerts, cells, days, version, masks)
    print(markdown(rep))
    if a.json:
        text = json.dumps(asdict(rep), indent=2)
        if a.json == "-":
            print(text)
        else:
            with open(a.json, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
