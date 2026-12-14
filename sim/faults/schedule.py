"""Fault timeline: scheduled faults from the config plus seeded random faults, day by day.

Random candidates for run day d (minutes [1440 d, 1440 (d + 1))) come from one RNG stream per
target and day (sim.rng.day_stream, Purpose.FAULTS):
  per cell, for each cell fault type in CELL_FAULT_TYPES order: n ~ Poisson(rate_per_cell_per_day),
  then for each of the n faults: start minute ~ U{0..1439}, duration ~ U{lo..hi} minutes, then
  the type's parameters ~ U(lo, hi); per gNB (index 0) the same for transport_bottleneck.

Acceptance (one fault per cell at a time; the processing order is fixed):
  1. carry-over: faults accepted on earlier days stay as they are;
  2. scheduled faults starting this day (they never overlap each other: config validation);
  3. gNB-level random candidates, by gNB (config order), then start minute;
  4. cell random candidates, by cell (gNB order, then index), then start minute.
A random candidate is dropped when it overlaps, on any shared cell, an accepted fault or any
scheduled fault of the run (scheduled faults always win, even when they start later).

Days are generated strictly in order and never depend on the run length, so a realtime run
(day by day, open-ended) and a backfill of N days produce the same faults.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from sim.config.models import (
    RANDOM_FAULT_ID_PREFIX,
    Scenario,
    ScheduledDegradation,
    ScheduledFault,
    ScheduledInterference,
    ScheduledTransport,
)
from sim.faults.model import CELL_FAULT_TYPES, Fault
from sim.rng import Purpose, day_stream
from sim.topology.build import Topology

MINUTES_PER_DAY = 1440


def _round(x: float) -> float:
    return round(float(x), 2)


class FaultSchedule:
    def __init__(self, scn: Scenario, topo: Topology, start_utc: datetime) -> None:
        self._scn = scn
        self._topo = topo
        self.start_utc = start_utc
        self.enabled = scn.faults.enabled
        self._cells_of_gnb: dict[int, tuple[str, ...]] = {}
        for c in topo.cells:
            self._cells_of_gnb.setdefault(c.gnb_id, ())
            self._cells_of_gnb[c.gnb_id] += (c.cell_id,)
        self._gnb_of_cell = {c.cell_id: c.gnb_id for c in topo.cells}
        self.scheduled: tuple[Fault, ...] = (
            tuple(self._from_config(f) for f in scn.faults.scheduled) if self.enabled else ()
        )
        self.accepted: list[Fault] = []
        self.dropped: list[Fault] = []  # random candidates rejected by the overlap rule
        self._next_day = 0

    # --- public -----------------------------------------------------------------------------

    def ensure(self, day: int) -> None:
        """Generate all days up to and including `day`."""
        while self._next_day <= day:
            self._generate(self._next_day)
            self._next_day += 1

    def faults_between(self, start_min: int, end_min: int) -> list[Fault]:
        """Accepted faults active at some minute of [start_min, end_min), by (start, id)."""
        if end_min <= start_min:
            return []
        self.ensure((end_min - 1) // MINUTES_PER_DAY)
        out = [f for f in self.accepted if f.start_min < end_min and start_min < f.end_min]
        return sorted(out, key=lambda f: (f.start_min, f.fault_id))

    def day(self, day: int) -> list[Fault]:
        lo = day * MINUTES_PER_DAY
        return self.faults_between(lo, lo + MINUTES_PER_DAY)

    # --- generation -------------------------------------------------------------------------

    def _from_config(self, f: ScheduledFault) -> Fault:
        offset = f.start_utc(self._scn.run.timezone) - self.start_utc
        if offset % timedelta(minutes=1):
            raise ValueError(f"fault {f.fault_id}: start is not on a whole minute of the run")
        start = offset // timedelta(minutes=1)
        rnd = self._scn.faults.random
        params: dict[str, float] = {}
        if isinstance(f, ScheduledTransport):
            gnb_id, cells = f.gnb_id, self._cells_of_gnb[f.gnb_id]
            params["capacity_cap_pct"] = f.capacity_cap_pct
        else:
            gnb_id, cells = self._gnb_of_cell[f.cell_id], (f.cell_id,)
            if isinstance(f, ScheduledInterference):
                params["sinr_drop_db"] = f.sinr_drop_db
            elif isinstance(f, ScheduledDegradation):
                g = rnd.gradual_degradation
                params["sinr_drift_db_per_day"] = f.sinr_drift_db_per_day or g.sinr_drift_db_per_day
                params["sinr_drift_max_db"] = g.sinr_drift_max_db
        return Fault(
            fault_id=f.fault_id,
            type=f.type,
            gnb_id=gnb_id,
            cells=cells,
            start_min=start,
            end_min=start + f.duration_min,
            params=tuple(params.items()),
            source="scheduled",
        )

    def _generate(self, day: int) -> None:
        if not self.enabled:
            return
        lo, hi = day * MINUTES_PER_DAY, (day + 1) * MINUTES_PER_DAY
        # 2. scheduled faults starting this day (day 0 also takes those that began before the run)
        for f in self.scheduled:
            if (lo <= f.start_min < hi or (day == 0 and f.start_min < 0)) and f.end_min > 0:
                self.accepted.append(f)
        # 3. gNB-level, 4. cell-level random candidates
        for candidate in self._gnb_candidates(day) + self._cell_candidates(day):
            if any(candidate.overlaps(f) for f in self.scheduled) or any(
                candidate.overlaps(f) for f in self.accepted
            ):
                self.dropped.append(candidate)
            else:
                self.accepted.append(candidate)

    def _gnb_candidates(self, day: int) -> list[Fault]:
        cfg = self._scn.faults.random.transport_bottleneck
        out: list[Fault] = []
        for g in self._scn.gnbs:
            rng = day_stream(self._scn.run.seed, g.gnb_id, 0, Purpose.FAULTS, day)
            found: list[Fault] = []
            for _ in range(int(rng.poisson(cfg.rate_per_gnb_per_day))):
                start, dur = self._span(rng, day, cfg.duration_min)
                cap = _round(rng.uniform(*cfg.capacity_cap_pct))
                fid = f"{RANDOM_FAULT_ID_PREFIX}{day:03d}-{g.gnb_id}-{len(found) + 1}"
                found.append(
                    Fault(
                        fid,
                        "transport_bottleneck",
                        g.gnb_id,
                        self._cells_of_gnb[g.gnb_id],
                        start,
                        start + dur,
                        (("capacity_cap_pct", cap),),
                        "random",
                    )
                )
            out += sorted(found, key=lambda f: (f.start_min, f.fault_id))
        return out

    def _cell_candidates(self, day: int) -> list[Fault]:
        rnd = self._scn.faults.random
        out: list[Fault] = []
        for c in self._topo.cells:
            rng = day_stream(self._scn.run.seed, c.gnb_id, c.index, Purpose.FAULTS, day)
            found: list[Fault] = []
            for ftype in CELL_FAULT_TYPES:
                cfg = getattr(rnd, ftype)
                for _ in range(int(rng.poisson(cfg.rate_per_cell_per_day))):
                    start, dur = self._span(rng, day, cfg.duration_min)
                    params: tuple[tuple[str, float], ...] = ()
                    if ftype == "interference_spike":
                        params = (("sinr_drop_db", _round(rng.uniform(*cfg.sinr_drop_db))),)
                    elif ftype == "gradual_degradation":
                        params = (
                            ("sinr_drift_db_per_day", cfg.sinr_drift_db_per_day),
                            ("sinr_drift_max_db", cfg.sinr_drift_max_db),
                        )
                    gnb_index = f"{c.gnb_id}c{c.index:03d}"
                    fid = f"{RANDOM_FAULT_ID_PREFIX}{day:03d}-{gnb_index}-{len(found) + 1}"
                    cells = (c.cell_id,)
                    end = start + dur
                    found.append(Fault(fid, ftype, c.gnb_id, cells, start, end, params, "random"))
            out += sorted(found, key=lambda f: (f.start_min, f.fault_id))
        return out

    @staticmethod
    def _span(rng: np.random.Generator, day: int, duration: tuple[int, int]) -> tuple[int, int]:
        start = day * MINUTES_PER_DAY + int(rng.integers(0, MINUTES_PER_DAY))
        return start, int(rng.integers(duration[0], duration[1] + 1))
