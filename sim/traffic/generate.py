"""Per cell per minute: active UEs and offered DL/UL load.

active_ues = peak_active_ues * load_scale * cell_load_mult * profile(local hour) * day_factor
             * noise
offered_dl = active_ues * dl_mbps_per_active_ue;  offered_ul = offered_dl * ul_dl_ratio
conn_ratio = rrc_conn_per_active_ue * (1 + rrc_conn_night_boost * (1 - shape)) * noise_rrc
  where shape = profile * day_factor / max(profile), in [0, 1] (1 at the weekday busy hour)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

from sim import require_reproducible_numpy
from sim.config.models import Scenario
from sim.rng import Purpose, cell_stream
from sim.timeutil import local_start_to_utc
from sim.topology.build import Topology
from sim.topology.variation import CellVariation, cell_variations
from sim.traffic.noise import Ar1LogNoise
from sim.traffic.profile import TimeGrid, day_factor, profile_level, time_grid

MINUTES_PER_DAY = 1440


@dataclass(frozen=True)
class TrafficDay:
    grid: TimeGrid
    active_ues: np.ndarray  # (n_cells, n_minutes)
    offered_dl_mbps: np.ndarray
    offered_ul_mbps: np.ndarray
    conn_ratio: np.ndarray  # RRC-connected UEs per active UE (ASSUMPTIONS.md C3)


class TrafficGenerator:
    """Generates the run day by day (UTC days of 1440 minutes from run.start_time)."""

    def __init__(
        self,
        scn: Scenario,
        topo: Topology,
        variations: list[CellVariation] | None = None,
        start_utc: datetime | None = None,
    ) -> None:
        """start_utc: first ROP (aware UTC, whole minute); default run.start_time (local)."""
        require_reproducible_numpy()
        self._scn = scn
        self._topo = topo
        self._var = variations if variations is not None else cell_variations(scn, topo)
        if start_utc is None:
            start_utc = local_start_to_utc(scn.run.start_time, scn.run.timezone)
        if start_utc.utcoffset() != timedelta(0) or start_utc.second or start_utc.microsecond:
            raise ValueError("start_utc must be an aware UTC datetime on a whole minute")
        self.start_utc: datetime = start_utc
        noise = scn.engine.noise
        phi = scn.engine.model.ar1_phi
        self._noise = [
            Ar1LogNoise(
                cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.TRAFFIC), noise.sigma, phi
            )
            for c in topo.cells
        ]
        m = scn.engine.model
        self._rrc_noise = [
            Ar1LogNoise(
                cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.RRC_RATIO),
                m.rrc_conn_noise_sigma,
                phi,
            )
            for c in topo.cells
        ]
        self._next_day = 0

    def day(self, day_index: int) -> TrafficDay:
        if day_index != self._next_day:
            raise ValueError(f"days must be generated in order: expected {self._next_day}")
        self._next_day += 1
        scn = self._scn
        start = self.start_utc + timedelta(minutes=MINUTES_PER_DAY * day_index)
        grid = time_grid(start, MINUTES_PER_DAY, scn.run.timezone, scn.calendar.holidays)

        shape = (len(self._topo.cells), MINUTES_PER_DAY)
        active = np.empty(shape)
        dl = np.empty(shape)
        ul = np.empty(shape)
        ratio = np.empty(shape)
        boost = scn.engine.model.rrc_conn_night_boost
        base_cache: dict[str, np.ndarray] = {}
        for c in self._topo.cells:
            p = scn.personas[c.persona]
            if c.persona not in base_cache:
                base_cache[c.persona] = profile_level(
                    p.diurnal_profile, grid.local_hour
                ) * day_factor(grid.weekend, p.weekend_factor)
            scale = p.peak_active_ues * c.load_scale * self._var[c.pos].load_mult
            row = scale * base_cache[c.persona]
            row = row * self._noise[c.pos].next(MINUTES_PER_DAY)
            active[c.pos] = row
            dl[c.pos] = row * p.dl_mbps_per_active_ue
            ul[c.pos] = dl[c.pos] * p.ul_dl_ratio
            norm = np.clip(base_cache[c.persona] / max(p.diurnal_profile), 0.0, 1.0)
            ratio[c.pos] = (
                p.rrc_conn_per_active_ue
                * (1.0 + boost * (1.0 - norm))
                * self._rrc_noise[c.pos].next(MINUTES_PER_DAY)
            )
        return TrafficDay(
            grid=grid,
            active_ues=active,
            offered_dl_mbps=dl,
            offered_ul_mbps=ul,
            conn_ratio=ratio,
        )
