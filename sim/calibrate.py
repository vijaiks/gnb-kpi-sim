"""Calibration report: run the engine (no output) and summarise the load and quality targets.

    python -m sim.calibrate --config config/scenario-1.v2.json --days 5

Reports, over the weekday minutes of the first `--days` days:
- per-cell busy-hour PRB: for each cell, the mean DL PRB% of each local hour, averaged over
  weekdays; the busy hour is the hour with the highest mean (ASSUMPTIONS.md, "Calibration")
- the distribution of that value over all cells and per cell group (targets: most cells 40-80%,
  about 10% of cells above 90%)
- residual / total DL TB ratio by SINR band (target at good SINR: about 1e-3 or lower)
- RRC setup failure rate overall and by SINR band
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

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
    for d in range(days):
        t = traffic.day(d)
        res = engine.day(t)
        wd = ~t.grid.weekend
        hours = np.floor(t.grid.local_hour).astype(int)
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
        )
        for c in topo.cells
    ]
    return cells, band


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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sim.calibrate", description=__doc__.split("\n")[0])
    p.add_argument("--config", required=True)
    p.add_argument("--days", type=int, default=5, help="days from run.start_time (default 5)")
    p.add_argument("--cells", action="store_true", help="also list every cell")
    args = p.parse_args(argv)
    cells, band = collect(load_scenario(args.config), args.days)
    out = summarise(cells, band)
    if args.cells:
        out["cell_list"] = [c.__dict__ for c in cells]
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
