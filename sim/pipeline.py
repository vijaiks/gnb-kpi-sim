"""One run day end to end: traffic -> scenario events -> faults (and energy-saving sleep) ->
integer UEs -> engine.

Used by sim.run and the tests, so the order of the stages exists in one place only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

import numpy as np

from sim.config.models import Scenario
from sim.engine import Engine
from sim.engine.gnb import GnbMinutes
from sim.engine.model import CellMinutes
from sim.events.scenario import Occurrence, ScenarioEvents
from sim.faults.apply import DayFaults, day_effects
from sim.faults.schedule import MINUTES_PER_DAY, FaultSchedule
from sim.faults.traffic import Spill, apply_events, apply_faults
from sim.topology.build import Topology
from sim.topology.variation import CellVariation, cell_variations
from sim.traffic.active_ues import ActiveUeSampler
from sim.traffic.generate import TrafficDay, TrafficGenerator


@dataclass(frozen=True)
class SimDay:
    index: int
    traffic: TrafficDay  # after events and faults: mean active UEs and offered load
    ue_traffic: TrafficDay  # after integer UE sampling (L7): what the engine sees
    faults: DayFaults
    crowd: tuple[Occurrence, ...]  # crowd occurrences active during the day
    spills: tuple[Spill, ...]  # outage spillover
    spill_events: tuple[Occurrence, ...]  # one per cell_outage active during the day
    results: list[CellMinutes]
    gnbs: list[GnbMinutes]  # GNBCUUPFunction and PEE, in config gNB order
    es_spills: tuple[Spill, ...] = ()  # energy-saving sleep: load handed to neighbours, lost


@dataclass
class _Stage:
    """The part of a day no control action changes (computed once per day), and the engine's
    random-stream states at the start and the end of the day."""

    index: int
    traffic: TrafficDay  # after events, before faults
    faults: DayFaults
    crowd: tuple[Occurrence, ...]
    spill_events: tuple[Occurrence, ...]
    rng_start: list
    rng_end: list | None = None


class DayPipeline:
    def __init__(
        self,
        scn: Scenario,
        topo: Topology,
        variations: list[CellVariation] | None = None,
        start_utc: datetime | None = None,
    ) -> None:
        var = variations if variations is not None else cell_variations(scn, topo)
        self.traffic = TrafficGenerator(scn, topo, var, start_utc=start_utc)
        self.start_utc = self.traffic.start_utc
        self.engine = Engine(scn, topo, var)
        self.faults = FaultSchedule(scn, topo, self.start_utc)
        self.events = ScenarioEvents(scn, topo, self.start_utc)
        self.ues = ActiveUeSampler(scn, topo)
        self._topo = topo
        self._littles_law = scn.engine.active_ues == "littles_law"
        self._has_spillover = any(e.type == "spillover" for e in scn.events)
        # energy-saving sleep: the same-carrier neighbours take the load (ASSUMPTIONS.md A4)
        by_id = topo.by_id()
        self._es_absorbers = [
            [by_id[n].pos for n in c.neighbours if by_id[n].carrier == c.carrier]
            for c in topo.cells
        ]
        self._es_share = scn.actions.es_absorb_share
        self._stage: _Stage | None = None

    def day(self, index: int, es_sleep: np.ndarray | None = None) -> SimDay:
        """Day `index` with energy-saving sleep es_sleep ((n_cells, 1440) bool, None = none).

        The same day may be computed again with another sleep mask (a control action applied
        mid-day): traffic, events and faults are computed once per day, and the engine's random
        streams restart from their state at the start of the day each time. After every
        computation they are left where a day without sleep leaves them, so later days draw the
        same numbers with or without actions (ASSUMPTIONS.md A7)."""
        if es_sleep is not None and not es_sleep.any():
            es_sleep = None
        st = self._stage
        if st is None or st.index != index:
            st = self._stage = self._first_stage(index)
        if st.rng_end is None:
            base = self._compute(st, None)
            st.rng_end = self.engine.rng_state()
            if es_sleep is None:
                return base
        self.engine.set_rng_state(st.rng_start)
        try:
            return self._compute(st, es_sleep)
        finally:
            self.engine.set_rng_state(st.rng_end)

    def _first_stage(self, index: int) -> _Stage:
        t = self.traffic.day(index)
        eff = day_effects(self.faults, self._topo, index)
        mult, crowd = self.events.multiplier(index * MINUTES_PER_DAY, MINUTES_PER_DAY)
        t = apply_events(t, mult)
        spill_events = (
            tuple(self.events.spillover(f) for f in eff.faults if f.type == "cell_outage")
            if self._has_spillover
            else ()
        )
        return _Stage(index, t, eff, tuple(crowd), spill_events, self.engine.rng_state())

    def _compute(self, st: _Stage, es_sleep: np.ndarray | None) -> SimDay:
        eff = st.faults if es_sleep is None else replace(st.faults, es_requested=es_sleep)
        pre = st.traffic
        t, spills = apply_faults(
            pre,
            eff,
            self.engine.neighbours,
            self.events.spillover_share,
            lambda j: self.engine.nominal_capacity_dl(j, eff.sinr_drop_db[j], eff.capacity_cap[j]),
            self.engine.idle_floors,
            es_absorbers=self._es_absorbers,
            es_share=self._es_share,
        )
        # Little's law (ASSUMPTIONS.md L8): time-in-system factors from the cell load
        stretch = self.engine.stretch(t, eff) if self._littles_law else None
        t_ue, ues = self.ues.day(t, st.index, stretch)
        results, gnbs = self.engine.day_with_gnbs(t_ue, eff, pre, ues, stretch)
        return SimDay(
            index=st.index,
            traffic=t,
            ue_traffic=t_ue,
            faults=eff,
            crowd=st.crowd,
            spills=tuple(s for s in spills if s.kind == "outage"),
            spill_events=st.spill_events,
            results=results,
            gnbs=gnbs,
            es_spills=tuple(s for s in spills if s.kind == "es"),
        )
