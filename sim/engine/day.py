"""Run the engine for all cells over one traffic day."""

from __future__ import annotations

import numpy as np

from sim.config.models import Scenario
from sim.engine.model import (
    SAMPLES_PER_ROP,
    CellFaults,
    CellMinutes,
    CellRadio,
    link_capacity_mbps,
    nominal_utilisation,
    simulate_cell,
)
from sim.faults.apply import DayFaults
from sim.rng import Purpose, cell_stream
from sim.topology.build import Topology
from sim.topology.variation import CellVariation, cell_variations
from sim.traffic.generate import TrafficDay


class InvariantError(AssertionError):
    """An engine output broke a sanity invariant (CLAUDE.md)."""


class Engine:
    def __init__(
        self, scn: Scenario, topo: Topology, variations: list[CellVariation] | None = None
    ) -> None:
        self._scn = scn
        self._topo = topo
        m = scn.engine.model
        var = variations if variations is not None else cell_variations(scn, topo)
        self._radios = [
            CellRadio.from_config(
                scn.personas[c.persona], scn.carriers[c.carrier], m, var[c.pos].sinr_offset_db
            )
            for c in topo.cells
        ]
        self._rngs = [
            cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.ENGINE) for c in topo.cells
        ]
        self._rngs_p3 = [
            cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.ENGINE_P3) for c in topo.cells
        ]
        index = topo.by_id()
        self._nbrs = [[index[n].pos for n in c.neighbours] for c in topo.cells]

    def nominal_capacity_dl(
        self, pos: int, sinr_drop_db: np.ndarray, capacity_cap: np.ndarray
    ) -> np.ndarray:
        """Interference-free DL capacity (Mbit/s) per minute with fault SINR drop and cap."""
        r, m = self._radios[pos], self._scn.engine.model
        cap, _ = link_capacity_mbps(r.sinr_mean_db - sinr_drop_db, r, m, uplink=False)
        return cap * capacity_cap

    @property
    def neighbours(self) -> list[list[int]]:
        return self._nbrs

    @property
    def idle_floors(self) -> list[float]:
        return [r.idle_prb_floor for r in self._radios]

    def day(self, t: TrafficDay, faults: DayFaults | None = None) -> list[CellMinutes]:
        """faults: the day's fault effects; a cell in outage adds no interference to its
        neighbours, a sleeping cell (no traffic) still radiates its idle common channels."""
        m = self._scn.engine.model
        coupling = self._scn.engine.interference_coupling
        u0 = [nominal_utilisation(t.offered_dl_mbps[i], r, m) for i, r in enumerate(self._radios)]
        if faults is not None and faults.outage.any():
            u0 = [np.where(faults.outage[i], 0.0, u) for i, u in enumerate(u0)]
        n = len(t.grid)
        out: list[CellMinutes] = []
        for i, r in enumerate(self._radios):
            fx = (
                CellFaults(faults.outage[i], faults.sinr_drop_db[i], faults.capacity_cap[i])
                if faults is not None
                else CellFaults.none(n)
            )
            out.append(
                simulate_cell(
                    r,
                    m,
                    coupling,
                    t.active_ues[i],
                    t.offered_dl_mbps[i],
                    t.offered_ul_mbps[i],
                    neighbour_mean(u0, self._nbrs[i], len(t.grid)),
                    self._rngs[i],
                    t.conn_ratio[i],
                    self._rngs_p3[i],
                    fx,
                )
            )
        if self._scn.engine.consistency_checks:
            for c, res in zip(self._topo.cells, out, strict=True):
                check_invariants(c.cell_id, res, t.active_ues[c.pos])
        return out


def neighbour_mean(u0: list[np.ndarray], nbrs: list[int], n: int) -> np.ndarray:
    """Mean neighbour utilisation, summed in the cell's fixed neighbour order (deterministic)."""
    if not nbrs:
        return np.zeros(n)
    acc = np.zeros(n)
    for j in nbrs:
        acc = acc + u0[j]
    return acc / len(nbrs)


def check_invariants(cell_id: str, r: CellMinutes, active_ues: np.ndarray) -> None:
    problems = []
    if not ((r.util_dl >= 0) & (r.util_dl <= 1) & (r.util_ul >= 0) & (r.util_ul <= 1)).all():
        problems.append("PRB utilisation outside 0..1")
    if (r.estab_succ > r.estab_att).any():
        problems.append("RRC.ConnEstabSucc > RRC.ConnEstabAtt")
    if not ((r.tb_resid_dl <= r.tb_err_dl) & (r.tb_err_dl <= r.tb_tot_dl)).all():
        problems.append("TB residual <= error <= total violated")
    if (r.conn_max < r.conn_mean).any():
        problems.append("RRC.ConnMax < RRC.ConnMean")
    if (r.cqi_counts < 0).any():
        problems.append("negative CQI bin")
    if ((active_ues > 0) & (r.cqi_counts.sum(axis=1) == 0)).any():
        problems.append("no CQI reports while traffic > 0")
    vols = (r.thp_vol_dl_kbit, r.thp_time_dl_ms, r.thp_vol_ul_kbit, r.thp_time_ul_ms)
    if any((v < 0).any() for v in vols):
        problems.append("negative throughput volume or time")
    # Phase 3
    if not ((r.tb_resid_ul <= r.tb_err_ul) & (r.tb_err_ul <= r.tb_tot_ul)).all():
        problems.append("UL TB residual <= error <= total violated")
    if not np.array_equal(r.pdsch_mcs.sum(axis=1), r.tb_tot_dl):
        problems.append("CARR.PDSCHMCSDist total != TB.TotNbrDl")
    if not np.array_equal(r.pusch_mcs.sum(axis=1), r.tb_tot_ul):
        problems.append("CARR.PUSCHMCSDist total != TB.TotNbrUl")
    if (r.prb_dist < 0).any() or (r.pdsch_mcs < 0).any() or (r.pusch_mcs < 0).any():
        problems.append("negative distribution bin")
    avail = ~r.outage
    if not np.array_equal(r.prb_dist.sum(axis=1), np.where(avail, SAMPLES_PER_ROP, 0)):
        problems.append("RRU.PrbTotDlDist must hold 60 samples per available minute")
    if (np.abs(r.prb_sample_mean[avail] - r.util_dl[avail]) > 1e-9).any():
        problems.append("mean of the PrbTotDlDist samples != RRU.PrbDl")
    if (r.max_active_dl < r.active_ues).any() or (r.max_active_ul < r.active_ues_ul).any():
        problems.append("DRB.MaxActiveUe < DRB.MeanActiveUe")
    if (r.rlc_delay < 0).any() or (r.air_if_delay < 0).any():
        problems.append("negative delay")
    if (r.rach_a < 0).any() or (r.rach_b < 0).any():
        problems.append("negative RACH preambles")
    if not np.isin(r.cell_avail_pct, (0.0, 100.0)).all():
        problems.append("CellAvailNRCellDU not 0 or 100")
    if (r.util_dl[r.outage] != 0).any() or (r.util_ul[r.outage] != 0).any():
        problems.append("PRB use during an outage")
    arrays = (r.sinr_db, r.ue_thp_dl_kbps, r.ue_thp_ul_kbps, r.conn_mean, *vols)
    arrays += (r.rlc_delay, r.air_if_delay)
    if not all(np.isfinite(a).all() for a in arrays):
        problems.append("non-finite value")
    if problems:
        raise InvariantError(f"{cell_id}: " + "; ".join(problems))
