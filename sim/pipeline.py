"""One run day end to end: traffic -> scenario events -> faults -> integer UEs -> engine.

Used by sim.run and the tests, so the order of the stages exists in one place only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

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
    spills: tuple[Spill, ...]
    spill_events: tuple[Occurrence, ...]  # one per cell_outage active during the day
    results: list[CellMinutes]
    gnbs: list[GnbMinutes]  # GNBCUUPFunction and PEE, in config gNB order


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
        self._has_spillover = any(e.type == "spillover" for e in scn.events)

    def day(self, index: int) -> SimDay:
        t = self.traffic.day(index)
        eff = day_effects(self.faults, self._topo, index)
        mult, crowd = self.events.multiplier(index * MINUTES_PER_DAY, MINUTES_PER_DAY)
        t = apply_events(t, mult)
        pre = t
        t, spills = apply_faults(
            t,
            eff,
            self.engine.neighbours,
            self.events.spillover_share,
            lambda j: self.engine.nominal_capacity_dl(j, eff.sinr_drop_db[j], eff.capacity_cap[j]),
            self.engine.idle_floors,
        )
        spill_events = (
            tuple(self.events.spillover(f) for f in eff.faults if f.type == "cell_outage")
            if self._has_spillover
            else ()
        )
        t_ue, ues = self.ues.day(t, index)
        results, gnbs = self.engine.day_with_gnbs(t_ue, eff, pre, ues)
        return SimDay(
            index=index,
            traffic=t,
            ue_traffic=t_ue,
            faults=eff,
            crowd=tuple(crowd),
            spills=tuple(spills),
            spill_events=spill_events,
            results=results,
            gnbs=gnbs,
        )
