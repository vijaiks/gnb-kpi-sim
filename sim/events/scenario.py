"""Scenario events: recurring crowd events (stadium match) and outage spillover.

Occurrences are in run minutes (minute m = ROP starting at run start + m minutes), like faults.
- crowd: one occurrence per local date whose weekday matches; [start, end) local wall-clock time
  in run.timezone. Offered load and active UEs of the target group x multiplier
      m(t) = 1 + (load_multiplier - 1) * min(1, (t - start + 1) / ramp, (end - t) / ramp)
  for t in [start, end): a linear ramp up over the first ramp_minutes and down over the last
  (m > 1 in every minute of the occurrence, 1 outside).
- spillover: one occurrence per cell_outage fault (same span), targeting the outage cell's
  neighbours, linked by parent_fault_id. Context only: never listed in active_faults.
Labels on ran.event.v1 have type scenario_event and fault_id = the occurrence id (ev-...).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

import numpy as np

from sim.config.models import WEEKDAYS, CrowdEvent, Scenario
from sim.faults.model import Fault
from sim.timeutil import load_zone, local_to_utc_strict
from sim.topology.build import Topology

MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Occurrence:
    occurrence_id: str
    event_id: str
    kind: str
    source: Literal["recurring", "derived"]
    gnb_id: int
    cells: tuple[str, ...]
    start_min: int
    end_min: int
    params: tuple[tuple[str, float], ...]
    parent_fault_id: str | None = None

    def active(self, minute: int) -> bool:
        return self.start_min <= minute < self.end_min


def crowd_multiplier(occ: Occurrence, minutes: np.ndarray) -> np.ndarray:
    """Multiplier at the given run minutes (1 outside the occurrence)."""
    p = dict(occ.params)
    peak, ramp = p["load_multiplier"], p["ramp_minutes"]
    inside = (minutes >= occ.start_min) & (minutes < occ.end_min)
    if ramp > 0:
        up = (minutes - occ.start_min + 1) / ramp
        down = (occ.end_min - minutes) / ramp
        level = np.minimum(1.0, np.minimum(up, down))
    else:
        level = np.ones(len(minutes))
    return np.where(inside, 1.0 + (peak - 1.0) * level, 1.0)


class ScenarioEvents:
    def __init__(self, scn: Scenario, topo: Topology, start_utc: datetime) -> None:
        self._scn = scn
        self._topo = topo
        self.start_utc = start_utc
        self._zone = load_zone(scn.run.timezone)
        self._crowds = [e for e in scn.events if isinstance(e, CrowdEvent)]
        self.spillover_share = scn.spillover_share
        self._spill_id = next(
            (e.event_id for e in scn.events if e.type == "spillover"), "neighbour-spillover"
        )
        self._group_cells: dict[str, tuple[str, ...]] = {}
        for c in topo.cells:
            self._group_cells[c.group_id] = self._group_cells.get(c.group_id, ()) + (c.cell_id,)
        self._gnb_of_cell = {c.cell_id: c.gnb_id for c in topo.cells}
        self._by_id = topo.by_id()

    def crowd_occurrences(self, lo_min: int, hi_min: int) -> list[Occurrence]:
        """Crowd occurrences active at some minute of [lo_min, hi_min), by (start, id)."""
        out: list[Occurrence] = []
        first = (self.start_utc + lo_min * MINUTE).astimezone(self._zone).date()
        last = (self.start_utc + hi_min * MINUTE).astimezone(self._zone).date()
        for e in self._crowds:
            cells = self._group_cells[e.target.group_id]
            d = first - timedelta(days=1)
            while d <= last:
                if WEEKDAYS[d.weekday()] == e.recurrence.weekday:
                    occ = self._crowd(e, d, cells)
                    if occ.start_min < hi_min and lo_min < occ.end_min:
                        out.append(occ)
                d += timedelta(days=1)
        return sorted(out, key=lambda o: (o.start_min, o.occurrence_id))

    def _crowd(self, e: CrowdEvent, d: date, cells: tuple[str, ...]) -> Occurrence:
        def run_minute(minute_of_day: int) -> int:
            local = datetime(d.year, d.month, d.day) + timedelta(minutes=minute_of_day)
            return (local_to_utc_strict(local, self._scn.run.timezone) - self.start_utc) // MINUTE

        return Occurrence(
            occurrence_id=f"ev-{e.event_id}-{d:%Y%m%d}",
            event_id=e.event_id,
            kind=e.kind,
            source="recurring",
            gnb_id=self._gnb_of_cell[cells[0]],
            cells=cells,
            start_min=run_minute(e.recurrence.start_minute),
            end_min=run_minute(e.recurrence.end_minute),
            params=(
                ("load_multiplier", e.load_multiplier),
                ("ramp_minutes", float(e.ramp_minutes)),
            ),
        )

    def spillover(self, outage: Fault) -> Occurrence:
        nbrs = self._by_id[outage.cells[0]].neighbours
        return Occurrence(
            occurrence_id=f"ev-spill-{outage.fault_id}",
            event_id=self._spill_id,
            kind="spillover",
            source="derived",
            gnb_id=outage.gnb_id,
            cells=tuple(nbrs),
            start_min=outage.start_min,
            end_min=outage.end_min,
            params=(("absorb_share", self.spillover_share),),
            parent_fault_id=outage.fault_id,
        )

    def multiplier(self, lo_min: int, n: int) -> tuple[np.ndarray, list[Occurrence]]:
        """(n_cells, n) crowd multiplier for minutes [lo_min, lo_min + n), and the occurrences."""
        mult = np.ones((len(self._topo.cells), n))
        minutes = np.arange(lo_min, lo_min + n)
        occs = self.crowd_occurrences(lo_min, lo_min + n)
        for occ in occs:
            m = crowd_multiplier(occ, minutes)
            for cid in occ.cells:
                mult[self._by_id[cid].pos] *= m
        return mult, occs


def event_label(
    occ: Occurrence,
    phase: Literal["start", "end"],
    *,
    run_id: str,
    topo: Topology,
    run_start_utc: datetime,
    published_at: datetime,
    stop_min: int | None = None,
) -> dict[str, Any]:
    """stop_min: as in sim.faults.labels.fault_label (truncated end label, real stop time)."""
    if stop_min is not None and not (phase == "end" and occ.start_min < stop_min < occ.end_min):
        raise ValueError(f"{occ.occurrence_id}: stop minute {stop_min} is not inside it")
    end_min = occ.end_min if stop_min is None else stop_min
    by_id = topo.by_id()
    dns = [dn for cid in occ.cells for dn in (by_id[cid].du_ldn, by_id[cid].cu_ldn)]
    return {
        "run_id": run_id,
        "fault_id": occ.occurrence_id,
        "phase": phase,
        "type": "scenario_event",
        "source": occ.source,
        "scenario": {
            "event_id": occ.event_id,
            "kind": occ.kind,
            "parent_fault_id": occ.parent_fault_id,
        },
        "gnb_id": occ.gnb_id,
        "target_dns": dns,
        "start": (run_start_utc + occ.start_min * MINUTE).isoformat(),
        "end": (run_start_utc + end_min * MINUTE).isoformat(),
        "params": dict(occ.params),
        "published_at": published_at.isoformat(),
        "truncated": stop_min is not None,
    }
