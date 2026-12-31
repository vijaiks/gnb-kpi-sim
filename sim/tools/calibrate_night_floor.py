"""Night-floor calibration: healthy silent cell-minutes and silent streaks per persona.

    python -m sim.tools.calibrate_night_floor                      # current config, all personas
    python -m sim.tools.calibrate_night_floor --persona rural --scale 1 0.5 0.4
    python -m sim.tools.calibrate_night_floor --days 14 --config config/scenario-1.v2.json

Runs only the traffic model and the integer active-UE sampler (no engine, no faults, no
events), so every silent minute it counts is a healthy one. For each persona and each scale
factor f it multiplies the persona's ``diurnal_profile`` values for local hours ``--hours``
(default 01-05) by f and reports, over ``--days`` days of that persona's cells:

- mean lambda (mean active UEs) in the local window ``--window`` (default 02:00-05:00)
- silent cell-minutes: minutes in which all 60 per-second samples are 0 UEs
- silent streaks >= ``--streak`` minutes (default 5) per 1,000 cell-days, all day and those
  starting in the window
- the longest streak

Seed, tau (``engine.model.active_session_s``), timezone and start come from the config, so the
numbers are reproducible. Results and the targets they were calibrated to are in
sim/engine/ASSUMPTIONS.md (T3a and "Calibration: night floor").
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass

import numpy as np

from sim.config import parse_scenario, read_config
from sim.engine import Engine
from sim.rng import Purpose, day_stream
from sim.topology import build_topology
from sim.traffic.active_ues import session_samples
from sim.traffic.generate import TrafficGenerator


def silent_runs(silent: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Start indices and lengths of the runs of True in a 1-D boolean array."""
    edges = np.diff(np.concatenate([[0], silent.astype(np.int8), [0]]))
    start = np.flatnonzero(edges == 1)
    return start, np.flatnonzero(edges == -1) - start


@dataclass
class FloorResult:
    persona: str
    factor: float
    night_values: list[float]
    lam_window: float
    silent_pct: float
    streaks_per_1000: float
    window_streaks_per_1000: float
    longest: int
    cells: int


def sweep(
    raw: dict,
    persona: str,
    factor: float,
    days: int,
    hours: range,
    window: tuple[float, float],
    streak: int,
) -> FloorResult:
    raw = copy.deepcopy(raw)
    prof = raw["personas"][persona]["diurnal_profile"]
    for h in hours:
        prof[h] = round(prof[h] * factor, 6)
    scn = parse_scenario(raw)
    topo = build_topology(scn)
    cells = [c for c in topo.cells if c.persona == persona]
    gen = TrafficGenerator(scn, topo)
    # Little's law (L8): the session lifetimes stretch with the cell load, as in the pipeline
    engine = Engine(scn, topo) if scn.engine.active_ues == "littles_law" else None
    seed, tau = scn.run.seed, scn.engine.model.active_session_s
    silent = n_streak = n_window = longest = 0
    lam_window: list[float] = []
    for d in range(days):
        t = gen.day(d)
        stretch = engine.stretch(t) if engine is not None else None
        in_window = (t.grid.local_hour >= window[0]) & (t.grid.local_hour < window[1])
        for c in cells:
            lam = t.active_ues[c.pos]
            s = session_samples(
                lam,
                tau,
                day_stream(seed, c.gnb_id, c.index, Purpose.ACTIVE_UES, d),
                day_stream(seed, c.gnb_id, c.index, Purpose.ACTIVE_UES_TIMES, d),
                None if stretch is None else stretch[c.pos],
            )
            z = s.sum(axis=1) == 0
            silent += int(z.sum())
            lam_window.append(float(lam[in_window].mean()))
            start, length = silent_runs(z)
            long_ = length >= streak
            n_streak += int(long_.sum())
            n_window += int((long_ & in_window[start]).sum())
            longest = max(longest, int(length.max(initial=0)))
    cell_days = len(cells) * days
    return FloorResult(
        persona=persona,
        factor=factor,
        night_values=[prof[h] for h in hours],
        lam_window=float(np.mean(lam_window)),
        silent_pct=100.0 * silent / (cell_days * len(z)),
        streaks_per_1000=1000.0 * n_streak / cell_days,
        window_streaks_per_1000=1000.0 * n_window / cell_days,
        longest=longest,
        cells=len(cells),
    )


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--config", default="config/scenario-1.v2.json")
    ap.add_argument("--persona", action="append", help="repeatable; default: all personas")
    ap.add_argument("--scale", type=float, nargs="+", default=[1.0], help="factors f to apply")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--hours", default="1-5", help="local profile hours scaled by f (inclusive)")
    ap.add_argument("--window", default="2-5", help="local-hour window for lambda and streaks")
    ap.add_argument("--streak", type=int, default=5, help="minimum streak length in minutes")
    a = ap.parse_args(argv)
    raw = read_config(a.config)
    h0, h1 = (int(x) for x in a.hours.split("-"))
    w0, w1 = (float(x) for x in a.window.split("-"))
    personas = a.persona or list(raw["personas"])
    print(
        f"{'persona':14s} {'f':>5s}  {'hours ' + a.hours:34s} {'lam ' + a.window:>8s} "
        f"{'silent%':>8s} {'streaks':>8s} {'in win':>7s} {'longest':>7s} {'cells':>5s}"
    )
    for p in personas:
        for f in a.scale:
            r = sweep(raw, p, f, a.days, range(h0, h1 + 1), (w0, w1), a.streak)
            vals = " ".join(f"{v:g}" for v in r.night_values)
            print(
                f"{r.persona:14s} {r.factor:5g}  {vals:34s} {r.lam_window:8.2f} "
                f"{r.silent_pct:8.3f} {r.streaks_per_1000:8.1f} {r.window_streaks_per_1000:7.1f} "
                f"{r.longest:7d} {r.cells:5d}",
                flush=True,
            )


if __name__ == "__main__":
    main()
