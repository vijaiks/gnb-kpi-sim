"""Calibration report: run the engine (no output) and summarise the load and quality targets.

    python -m sim.calibrate --config config/scenario-1.v2.json --days 5

Reports, over the weekday minutes of the first `--days` days:
- per-cell busy-hour PRB: for each cell, the mean DL PRB% of each local hour, averaged over
  weekdays; the busy hour is the hour with the highest mean (ASSUMPTIONS.md, "Calibration")
- the distribution of that value over all cells and per cell group (targets: most cells 40-80%,
  about 10% of cells above 90%)
- residual / total DL TB ratio by SINR band (target at good SINR: about 1e-3 or lower)
- RRC setup failure rate overall and by SINR band
- per persona, over each cell's busy-hour minutes: median DL UE throughput (all minutes, and
  without the minutes where sessions abandon, Little's law L8); mean, p50 and p90 of
  DRB.MeanActiveUeDl and RRC.ConnMean; UEs with DL data in the buffer implied by the throughput
  counters (ThpTimeDl / 60 s, p50 and p90); DRB retainability (Sum DRB.RelActNbr /
  Sum DRB.SessionTime, TS 28.554 6.5.2, per second and per session-minute) and the share of
  established DRBs not released abnormally (100 x (1 - Sum DRB.RelActNbr / Sum DRB.EstabSucc), %)

With engine.active_ues = "littles_law" the engine gets the time-in-system factors of L8
(Engine.stretch) and the traffic model's mean UEs times them, as in the pipeline.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, replace

import numpy as np

from sim.config import load_scenario
from sim.config.models import Scenario
from sim.engine import Engine
from sim.topology import build_topology, cell_variations
from sim.traffic import TrafficGenerator

SINR_BANDS_DB = ((-np.inf, 0.0), (0.0, 5.0), (5.0, 10.0), (10.0, np.inf))


@dataclass
class CellBusyHour:
    cell_id: str
    group_id: str
    persona: str
    load_mult: float
    sinr_offset_db: float
    busy_hour: int
    busy_hour_prb_pct: float
    thp_kbps: list[float]  # DRB.UEThpDl of the busy-hour weekday minutes
    thp_kbps_no_abandon: list[float]
    active_ues: list[float]
    conn_mean: list[float]
    buffered_ues: list[float]  # ThpTimeDl / 60 s: UE-seconds with data in the buffer per second
    drb_rel_act: list[float]
    drb_session_s: list[float]
    drb_estab_succ: list[float]


def collect(scn: Scenario, days: int) -> tuple[list[CellBusyHour], dict]:
    topo = build_topology(scn)
    var = cell_variations(scn, topo)
    traffic = TrafficGenerator(scn, topo, var)
    engine = Engine(scn, topo, var)
    n = len(topo.cells)
    hour_sum = np.zeros((n, 24))
    hour_cnt = np.zeros(24)
    band = {
        "tb_tot": np.zeros(len(SINR_BANDS_DB)),
        "tb_resid": np.zeros(len(SINR_BANDS_DB)),
        "rrc_att": np.zeros(len(SINR_BANDS_DB)),
        "rrc_succ": np.zeros(len(SINR_BANDS_DB)),
    }
    littles = scn.engine.active_ues == "littles_law"
    per_hour: list[list[list[tuple]]] = [[[] for _ in range(24)] for _ in range(n)]
    for d in range(days):
        t = traffic.day(d)
        if littles:
            s = engine.stretch(t)
            t_ue = replace(t, active_ues=t.active_ues * s)
            res = engine.day_with_gnbs(t_ue, stretch=s)[0]
        else:
            res = engine.day_with_gnbs(t)[0]
        wd = ~t.grid.weekend
        hours = np.floor(t.grid.local_hour).astype(int)
        for i, r in enumerate(res):
            ab = r.abandoned_share if r.abandoned_share is not None else np.zeros(len(hours))
            for h in range(24):
                sel = wd & (hours == h)
                per_hour[i][h].append(
                    (
                        r.ue_thp_dl_kbps[sel],
                        ab[sel] > 0,
                        r.active_ues[sel],
                        r.conn_mean[sel],
                        r.thp_time_dl_ms[sel] / 60_000.0,
                        r.cu.drb_rel_act[sel],
                        r.cu.drb_session_s[sel],
                        r.cu.drb_succ[sel],
                    )
                )
        for h in range(24):
            sel = wd & (hours == h)
            hour_cnt[h] += sel.sum()
            for i, r in enumerate(res):
                hour_sum[i, h] += (r.util_dl[sel] * 100.0).sum()
        for r in res:
            for b, (lo, hi) in enumerate(SINR_BANDS_DB):
                sel = (r.sinr_db >= lo) & (r.sinr_db < hi)
                band["tb_tot"][b] += r.tb_tot_dl[sel].sum()
                band["tb_resid"][b] += r.tb_resid_dl[sel].sum()
                band["rrc_att"][b] += r.estab_att[sel].sum()
                band["rrc_succ"][b] += r.estab_succ[sel].sum()
    if hour_cnt.min() == 0:
        raise ValueError("need at least one full weekday (use --days >= 1 starting on a weekday)")
    hourly = hour_sum / hour_cnt
    cells = [
        CellBusyHour(
            cell_id=c.cell_id,
            group_id=c.group_id,
            persona=c.persona,
            load_mult=round(var[c.pos].load_mult, 3),
            sinr_offset_db=round(var[c.pos].sinr_offset_db, 2),
            busy_hour=int(hourly[c.pos].argmax()),
            busy_hour_prb_pct=round(float(hourly[c.pos].max()), 1),
            **_busy_minutes(per_hour[c.pos][int(hourly[c.pos].argmax())]),
        )
        for c in topo.cells
    ]
    return cells, band


def _busy_minutes(parts: list[tuple]) -> dict:
    thp = np.concatenate([p[0] for p in parts])
    ab = np.concatenate([p[1] for p in parts])
    col = [np.concatenate([p[k] for p in parts]).tolist() for k in range(2, 8)]
    return {
        "thp_kbps": thp.tolist(),
        "thp_kbps_no_abandon": thp[~ab].tolist(),
        "active_ues": col[0],
        "conn_mean": col[1],
        "buffered_ues": col[2],
        "drb_rel_act": col[3],
        "drb_session_s": col[4],
        "drb_estab_succ": col[5],
    }


def summarise(cells: list[CellBusyHour], band: dict) -> dict:
    v = np.array([c.busy_hour_prb_pct for c in cells])
    groups: dict[str, list[float]] = {}
    for c in cells:
        groups.setdefault(c.group_id, []).append(c.busy_hour_prb_pct)
    labels = [f"[{lo:g},{hi:g}) dB" for lo, hi in SINR_BANDS_DB]
    with np.errstate(invalid="ignore", divide="ignore"):
        resid = band["tb_resid"] / band["tb_tot"]
        rrc_fail = 1.0 - band["rrc_succ"] / band["rrc_att"]
    return {
        "cells": len(v),
        "busy_hour_prb_pct": {
            "p10": round(float(np.percentile(v, 10)), 1),
            "p50": round(float(np.percentile(v, 50)), 1),
            "p90": round(float(np.percentile(v, 90)), 1),
            "share_below_40": round(float((v < 40).mean()), 3),
            "share_40_80": round(float(((v >= 40) & (v <= 80)).mean()), 3),
            "share_80_90": round(float(((v > 80) & (v <= 90)).mean()), 3),
            "share_above_90": round(float((v > 90).mean()), 3),
        },
        "per_group": {
            g: {
                "cells": len(x),
                "min": min(x),
                "median": round(float(np.median(x)), 1),
                "max": max(x),
                "above_90": int(sum(1 for y in x if y > 90)),
            }
            for g, x in groups.items()
        },
        "busy_hour_per_persona": {
            p: {
                "ue_thp_dl_median_mbps": round(
                    float(np.median(_pool(cells, p, "thp_kbps"))) / 1e3, 2
                ),
                "ue_thp_dl_median_mbps_no_abandon": round(
                    float(np.median(_pool(cells, p, "thp_kbps_no_abandon"))) / 1e3, 2
                ),
                **{
                    f"{f}_{stat}": round(float(fn(_pool(cells, p, f))), 2)
                    for f in ("active_ues", "conn_mean", "buffered_ues")
                    for stat, fn in (
                        ("mean", np.mean),
                        ("p50", np.median),
                        ("p90", lambda x: np.percentile(x, 90)),
                    )
                },
                **_retainability(cells, p),
            }
            for p in sorted({c.persona for c in cells})
        },
        "residual_over_total_tb_dl": {
            lab: (None if not np.isfinite(r) else float(f"{r:.3g}"))
            for lab, r in zip(labels, resid, strict=True)
        },
        "rrc_setup_failure_rate": {
            "all": float(f"{1.0 - band['rrc_succ'].sum() / band['rrc_att'].sum():.3g}"),
            **{
                lab: (None if not np.isfinite(r) else float(f"{r:.3g}"))
                for lab, r in zip(labels, rrc_fail, strict=True)
            },
        },
    }


def _retainability(cells: list[CellBusyHour], persona: str) -> dict:
    rel = _pool(cells, persona, "drb_rel_act").sum()
    sess = _pool(cells, persona, "drb_session_s").sum()
    succ = _pool(cells, persona, "drb_estab_succ").sum()
    return {
        "drb_retainability_per_s": _ratio(rel, sess),
        "drb_abnormal_rel_per_session_min": _ratio(60.0 * rel, sess),
        "drb_retained_pct": float(f"{100.0 * (1.0 - rel / succ):.4f}") if succ > 0 else None,
    }


def _ratio(num: float, den: float) -> float | None:
    return float(f"{num / den:.4g}") if den > 0 else None


def _pool(cells: list[CellBusyHour], persona: str, field: str) -> np.ndarray:
    return np.concatenate([np.asarray(getattr(c, field)) for c in cells if c.persona == persona])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sim.calibrate", description=__doc__.split("\n")[0])
    p.add_argument("--config", required=True)
    p.add_argument("--days", type=int, default=5, help="days from run.start_time (default 5)")
    p.add_argument("--cells", action="store_true", help="also list every cell")
    args = p.parse_args(argv)
    cells, band = collect(load_scenario(args.config), args.days)
    out = summarise(cells, band)
    if args.cells:
        lists = (
            "thp_kbps",
            "thp_kbps_no_abandon",
            "active_ues",
            "conn_mean",
            "buffered_ues",
            "drb_rel_act",
            "drb_session_s",
            "drb_estab_succ",
        )
        out["cell_list"] = [{k: v for k, v in c.__dict__.items() if k not in lists} for c in cells]
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
