"""Run the engine for all cells over one traffic day."""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from sim.config.models import Scenario
from sim.engine.cu import cell_cu, check_cu, handovers, outage_bursts
from sim.engine.gnb import GnbMinutes, cell_power_s, check_gnb, gnb_minutes
from sim.engine.model import (
    SAMPLES_PER_ROP,
    CellFaults,
    CellMinutes,
    CellRadio,
    interference_loss_db,
    link_capacity_mbps,
    nominal_utilisation,
    simulate_cell,
    ue_stretch,
)
from sim.faults.apply import DayFaults
from sim.rng import Purpose, cell_stream
from sim.topology.build import Topology
from sim.topology.variation import CellVariation, cell_variations, relation_fail_base
from sim.traffic.active_ues import ActiveUeMinutes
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
        self._rngs_cu = [
            cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.CU) for c in topo.cells
        ]
        self._rngs_ho = [
            cell_stream(scn.run.seed, c.gnb_id, c.index, Purpose.MOBILITY) for c in topo.cells
        ]
        self._rel_fail = relation_fail_base(scn, topo)  # None: relation variation off
        index = topo.by_id()
        self._nbrs = [[index[n].pos for n in c.neighbours] for c in topo.cells]
        rate = m.ho_rate_per_conn_hour  # per RRC-connected UE and hour, by persona mobility
        mobility = [scn.personas[c.persona].mobility for c in topo.cells]
        self._ho_rate = np.array([rate[x] / 60.0 for x in mobility])
        self._pos_of = {c.cell_id: c.pos for c in topo.cells}
        self._gnb_ids = [g.gnb_id for g in scn.gnbs]
        self._gnb_of = [self._gnb_ids.index(c.gnb_id) for c in topo.cells]
        self._power = [scn.carriers[c.carrier].power_model_w for c in topo.cells]

    def nominal_capacity_dl(
        self, pos: int, sinr_drop_db: np.ndarray, capacity_cap: np.ndarray
    ) -> np.ndarray:
        """Interference-free DL capacity (Mbit/s) per minute with fault SINR drop and cap."""
        r, m = self._radios[pos], self._scn.engine.model
        cap, _ = link_capacity_mbps(r.sinr_mean_db - sinr_drop_db, r, m, uplink=False)
        return cap * capacity_cap

    def _streams(self) -> list[np.random.Generator]:
        return [*self._rngs, *self._rngs_p3, *self._rngs_cu, *self._rngs_ho]

    def rng_state(self) -> list[dict]:
        """States of every engine stream (they run across days), to compute a day again."""
        return [g.bit_generator.state for g in self._streams()]

    def set_rng_state(self, state: list[dict]) -> None:
        for g, s in zip(self._streams(), state, strict=True):
            g.bit_generator.state = s

    @property
    def neighbours(self) -> list[list[int]]:
        return self._nbrs

    @property
    def idle_floors(self) -> list[float]:
        return [r.idle_prb_floor for r in self._radios]

    def stretch(self, t: TrafficDay, faults: DayFaults | None = None) -> np.ndarray:
        """Little's law time-in-system factors (n_cells, minutes), ASSUMPTIONS.md L8.

        rho = offered DL / effective DL capacity of the minute: the SINR after the neighbours'
        interference (from their nominal load, as in day_with_gnbs), the fault SINR drop and
        the transport cap. Computed from the traffic model's load (before the integer UEs),
        so it is closed form: no iteration. A cell off air (outage, energy-saving sleep) gets 1.
        """
        m = self._scn.engine.model
        coupling = self._scn.engine.interference_coupling
        u0 = [nominal_utilisation(t.offered_dl_mbps[i], r, m) for i, r in enumerate(self._radios)]
        off = faults.radio_off if faults is not None else None
        if off is not None and off.any():
            u0 = [np.where(off[i], 0.0, u) for i, u in enumerate(u0)]
        n = len(t.grid)
        out = np.ones((len(self._radios), n))
        for i, r in enumerate(self._radios):
            u_nbr = neighbour_mean(u0, self._nbrs[i], n)
            loss = interference_loss_db(u_nbr, coupling, m.inr_full_load)
            sinr = r.sinr_mean_db - loss
            cap = 1.0
            if faults is not None:
                sinr = sinr - faults.sinr_drop_db[i]
                cap = faults.capacity_cap[i]
            c_dl, _ = link_capacity_mbps(sinr, r, m, uplink=False)
            eff = c_dl * cap
            rho = np.divide(t.offered_dl_mbps[i], eff, out=np.zeros(n), where=eff > 0)
            s = ue_stretch(rho, m.ue_stretch_rho_max, m.ue_stretch_max)
            out[i] = s if off is None else np.where(off[i], 1.0, s)
        return out

    def day(
        self, t: TrafficDay, faults: DayFaults | None = None, pre: TrafficDay | None = None
    ) -> list[CellMinutes]:
        """Cell results only; see day_with_gnbs."""
        return self.day_with_gnbs(t, faults, pre)[0]

    def day_with_gnbs(
        self,
        t: TrafficDay,
        faults: DayFaults | None = None,
        pre: TrafficDay | None = None,
        ues: list[ActiveUeMinutes] | None = None,
        stretch: np.ndarray | None = None,
    ) -> tuple[list[CellMinutes], list[GnbMinutes]]:
        """Cell results (NRCellDU / NRCellCU) and gNB results (GNBCUUPFunction / PEE), in
        topology and config order.

        faults: the day's fault effects; a cell in outage adds no interference to its
        neighbours, a sleeping cell (no traffic) still radiates its idle common channels.
        pre: the traffic before fault effects (after events), for the outage-start bursts.
        ues: per-cell statistics of the integer active-UE samples (t.active_ues is their mean).
        stretch: Little's law factors from Engine.stretch (L8); None: the v0.2.0 model."""
        m = self._scn.engine.model
        coupling = self._scn.engine.interference_coupling
        u0 = [nominal_utilisation(t.offered_dl_mbps[i], r, m) for i, r in enumerate(self._radios)]
        # outage or energy-saving sleep (A5): no transmission, so no interference to neighbours
        off = faults.radio_off if faults is not None else None
        es = faults.es_sleep if faults is not None else None
        if off is not None and off.any():
            u0 = [np.where(off[i], 0.0, u) for i, u in enumerate(u0)]
        n = len(t.grid)
        out: list[CellMinutes] = []
        power_s = np.zeros((len(self._gnb_ids), n, SAMPLES_PER_ROP))
        for i, r in enumerate(self._radios):
            fx = (
                CellFaults(
                    off[i],
                    faults.sinr_drop_db[i],
                    faults.capacity_cap[i],
                    es[i] if es is not None else None,
                )
                if faults is not None and off is not None
                else CellFaults.none(n)
            )
            res = simulate_cell(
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
                ues[i] if ues is not None else None,
                stretch[i] if stretch is not None else None,
            )
            # per-second power of the cell's radio unit; the samples are not kept (memory)
            power_s[self._gnb_of[i]] += cell_power_s(res.prb_samples, res.outage, self._power[i])
            out.append(replace(res, prb_samples=None))
        out = self._cu(t, out, faults, pre if pre is not None else t, stretch)
        gnbs = self._gnbs(out, power_s)
        if self._scn.engine.consistency_checks:
            for c, res in zip(self._topo.cells, out, strict=True):
                check_invariants(c.cell_id, res, t.active_ues[c.pos])
            check_handover_balance(out)
            for k, g in enumerate(gnbs):
                problems = check_gnb(g, m, self._scn.pm.granularity_sec, *self._power_bounds(k))
                if problems:
                    raise InvariantError(f"gNB {g.gnb_id}: " + "; ".join(problems))
        return out, gnbs

    def _abandon_releases(self, out: list[CellMinutes], stretch: np.ndarray) -> np.ndarray:
        """Abnormal DRB releases of abandoning sessions (L8), deterministic: rint(arrivals x
        abandoned share x DRBs per context); arrivals per minute = UEs / stretch x 60 / tau."""
        m = self._scn.engine.model
        rows = []
        for i, r in enumerate(out):
            if r.abandoned_share is None:
                rows.append(np.zeros(len(r.active_ues), dtype=np.int64))
                continue
            arrivals = r.active_ues / stretch[i] * 60.0 / m.active_session_s
            rows.append(np.rint(arrivals * r.abandoned_share * m.drbs_per_context).astype(np.int64))
        return np.stack(rows)

    def _cells_of(self, k: int) -> list[int]:
        return [i for i, g in enumerate(self._gnb_of) if g == k]

    def _power_bounds(self, k: int) -> tuple[float, float]:
        """gNB power with every cell asleep / every cell at max (W)."""
        base = self._scn.engine.model.gnb_baseband_w
        cells = self._cells_of(k)
        return (
            base + sum(self._power[i].sleep for i in cells),
            base + sum(self._power[i].max for i in cells),
        )

    def _gnbs(self, out: list[CellMinutes], power_s: np.ndarray) -> list[GnbMinutes]:
        m, gran = self._scn.engine.model, self._scn.pm.granularity_sec
        result = []
        for k, gnb_id in enumerate(self._gnb_ids):
            cells = [out[i] for i in self._cells_of(k)]
            result.append(
                gnb_minutes(
                    gnb_id,
                    power_s[k],
                    sum(r.dl_demand_mbps for r in cells),
                    sum(r.dl_transport_mbps for r in cells),
                    sum(r.thp_vol_dl_kbit for r in cells),
                    m,
                    gran,
                )
            )
        return result

    def _cu(
        self,
        t: TrafficDay,
        out: list[CellMinutes],
        faults: DayFaults | None,
        pre: TrafficDay,
        stretch: np.ndarray | None = None,
    ) -> list[CellMinutes]:
        m = self._scn.engine.model
        n_cells, n = len(out), len(t.grid)
        # a cell in energy-saving sleep is no handover or re-establishment target (A5)
        outage = faults.radio_off if faults is not None else np.zeros((n_cells, n), dtype=bool)
        sleeping = faults.sleeping if faults is not None else np.zeros((n_cells, n), dtype=bool)
        stack = lambda name: np.stack([getattr(r, name) for r in out])  # noqa: E731
        ho = handovers(
            stack("conn_mean"),
            stack("sinr_db"),
            stack("util_dl"),
            self._nbrs,
            outage,
            sleeping,
            self._ho_rate,
            m,
            self._rngs_ho,
            self._rel_fail,
        )
        if faults is not None and faults.outage.any():
            # UEs of the minute before each start (sampled, L7); at the day's first minute the
            # previous day is gone, so the pre-fault mean of that minute stands in
            first = pre.active_ues[:, :1]
            if (es := faults.es_sleep) is not None:  # asleep at the day's first minute: no UEs
                first = np.where(es[:, :1], 0.0, first)
            before = np.concatenate([first, t.active_ues[:, :-1]], axis=1)
            ratio = np.concatenate([pre.conn_ratio[:, :1], t.conn_ratio[:, :-1]], axis=1)
            rel, reest = outage_bursts(
                faults.faults,
                faults.day * n,
                before,
                before * ratio,
                self._nbrs,
                outage,
                sleeping,
                self._pos_of,
                m,
            )
        else:
            rel = reest = np.zeros((n_cells, n), dtype=np.int64)
        if stretch is not None:
            rel = rel + self._abandon_releases(out, stretch)
        return [
            replace(
                r,
                cu=cell_cu(
                    r.estab_succ,
                    r.active_ues,
                    r.conn_mean,
                    r.sinr_db,
                    r.util_dl,
                    r.thp_vol_dl_kbit,
                    r.thp_vol_ul_kbit,
                    rel[i],
                    reest[i],
                    ho,
                    i,
                    m,
                    self._rngs_cu[i],
                ),
            )
            for i, r in enumerate(out)
        ]


def check_handover_balance(out: list[CellMinutes]) -> None:
    """Per minute, outgoing intra-gNB handover attempts of all cells = incoming of all cells."""
    req = sum(r.cu.ho_intra_req for r in out if r.cu is not None)
    inc = sum(r.cu.ho_in_intra for r in out if r.cu is not None)
    if not np.array_equal(req, inc):
        raise InvariantError("outgoing intra-gNB HO attempts != incoming per minute")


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
    if (r.rach_a_cnt < 0).any() or (r.rach_b_cnt < 0).any():
        problems.append("negative RACH preambles")
    if not (
        np.array_equal(r.rach_a, np.rint(r.rach_a_cnt / 60.0))
        and np.array_equal(r.rach_b, np.rint(r.rach_b_cnt / 60.0))
    ):
        problems.append("RACH.PreambleA/BCell != rint(VS.RACH.PreambleA/BCellCnt / 60)")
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
    if r.cu is not None and (cu_problems := check_cu(cell_id, r.cu)):
        raise InvariantError("; ".join(cu_problems))
