"""Per-minute fault effects of one run day, as arrays the traffic model and engine consume.

Every effect is derived from the same Fault objects the labels are built from, so a label
exists exactly when an effect is applied (tests/test_faults.py checks both directions):
  outage[c, t]        cell_outage: no service (availability 0, no traffic, sleep power)
  sleeping[c, t]      sleeping_cell: available, but carries ~0 traffic
  sinr_drop_db[c, t]  interference_spike: the fault's drop; gradual_degradation:
                      min(drift_per_day * (t - start + 1) / 1440, max_drop) (> 0 from minute 1)
  capacity_cap[c, t]  transport_bottleneck: capacity_cap_pct / 100 on every cell of the gNB
                      (1.0 = no cap)
Energy-saving sleep (an applied cell_sleep, sim/actions) is not a fault and has no label; the
pipeline adds it as es_requested (ASSUMPTIONS.md A1-A8).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.faults.model import GNB_FAULT_TYPES, Fault
from sim.faults.schedule import MINUTES_PER_DAY, FaultSchedule
from sim.topology.build import Topology


@dataclass(frozen=True)
class Span:
    """A fault active on [lo, hi) minutes of the day (0..1440)."""

    fault_id: str
    lo: int
    hi: int


@dataclass(frozen=True)
class DayFaults:
    day: int
    faults: tuple[Fault, ...]  # active at some minute of the day, by (start, id)
    outage: np.ndarray  # (n_cells, 1440) bool
    sleeping: np.ndarray  # bool
    sinr_drop_db: np.ndarray  # float >= 0
    capacity_cap: np.ndarray  # float in (0, 1]
    cell_spans: tuple[tuple[Span, ...], ...]  # per cell position
    gnb_spans: dict[int, tuple[Span, ...]]  # per gNB: transport faults (CU-UP record only)
    # energy-saving sleep in force (applied cell_sleep, sim/actions), before precedence; None when
    # no cell sleeps this day. es_sleep is where it takes effect: not in an outage minute.
    es_requested: np.ndarray | None = None

    @property
    def es_sleep(self) -> np.ndarray | None:
        """(n_cells, 1440) bool: energy-saving sleep in effect (outage > sleep, ASSUMPTIONS.md
        A3); None when no cell sleeps this day."""
        if self.es_requested is None:
            return None
        return self.es_requested & ~self.outage

    @property
    def radio_off(self) -> np.ndarray:
        """Outage or energy-saving sleep: the cell transmits nothing and draws sleep power."""
        es = self.es_sleep
        return self.outage if es is None else self.outage | es

    def ids_at(self, spans: tuple[Span, ...], minute: int) -> list[str]:
        return [s.fault_id for s in spans if s.lo <= minute < s.hi]

    @property
    def any(self) -> bool:
        return bool(self.faults)


def day_effects(schedule: FaultSchedule, topo: Topology, day: int) -> DayFaults:
    n = len(topo.cells)
    shape = (n, MINUTES_PER_DAY)
    outage = np.zeros(shape, dtype=bool)
    sleeping = np.zeros(shape, dtype=bool)
    drop = np.zeros(shape)
    cap = np.ones(shape)
    cell_spans: list[list[Span]] = [[] for _ in range(n)]
    gnb_spans: dict[int, list[Span]] = {}
    pos = {c.cell_id: c.pos for c in topo.cells}
    base = day * MINUTES_PER_DAY
    faults = schedule.day(day)
    for f in faults:
        lo, hi = max(f.start_min - base, 0), min(f.end_min - base, MINUTES_PER_DAY)
        span = Span(f.fault_id, lo, hi)
        if f.type in GNB_FAULT_TYPES:
            gnb_spans.setdefault(f.gnb_id, []).append(span)
        for cell_id in f.cells:
            p = pos[cell_id]
            cell_spans[p].append(span)
            if f.type == "cell_outage":
                outage[p, lo:hi] = True
            elif f.type == "sleeping_cell":
                sleeping[p, lo:hi] = True
            elif f.type == "interference_spike":
                drop[p, lo:hi] += f.param("sinr_drop_db")
            elif f.type == "gradual_degradation":
                elapsed = np.arange(base + lo, base + hi) - f.start_min + 1
                rate = f.param("sinr_drift_db_per_day") / MINUTES_PER_DAY
                drop[p, lo:hi] += np.minimum(rate * elapsed, f.param("sinr_drift_max_db"))
            elif f.type == "transport_bottleneck":
                cap[p, lo:hi] = f.param("capacity_cap_pct") / 100.0
            else:  # pragma: no cover - config validation forbids other types
                raise ValueError(f"unknown fault type {f.type}")
    return DayFaults(
        day=day,
        faults=tuple(faults),
        outage=outage,
        sleeping=sleeping,
        sinr_drop_db=drop,
        capacity_cap=cap,
        cell_spans=tuple(tuple(s) for s in cell_spans),
        gnb_spans={g: tuple(s) for g, s in gnb_spans.items()},
    )
