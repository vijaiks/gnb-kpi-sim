"""NRCellCU counters and handovers for all cells of one day (ASSUMPTIONS.md C24-C30).

Runs after the per-cell DU engine, because handovers couple cells (the target's load decides
part of the failure rate, and incoming handovers set the target's dedicated RACH preambles).

Random streams (per cell, never shared):
- MOBILITY of the source cell, fixed order per source in topology order: attempts, inter-gNB
  split, target allocation (target by target in neighbour order), outcomes per target,
  inter-gNB outcomes, incoming handovers from external gNBs; then, per target in topology
  order, the contention-free share of its incoming handovers.
- CU of the cell, fixed order: UE context attempts, successes, extra DRBs, DRB successes,
  abnormal DRB releases, re-establishment attempts, successes, with-context split.
Outage start bursts (abnormal releases on the cell, re-establishments on its neighbours) are
deterministic, from the traffic the cell would have carried (after events, before faults).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.config.models import ModelConfig


@dataclass(frozen=True)
class CellCu:
    uecntx_att: np.ndarray
    uecntx_succ: np.ndarray
    drb_att: np.ndarray
    drb_succ: np.ndarray
    drb_rel_act: np.ndarray
    drb_session_s: np.ndarray
    reestab_att: np.ndarray
    reestab_succ_with: np.ndarray
    reestab_succ_without: np.ndarray
    ho_intra_req: np.ndarray
    ho_intra_succ: np.ndarray
    ho_inter_req: np.ndarray
    ho_inter_succ: np.ndarray
    ho_in_intra: np.ndarray  # incoming intra-gNB handover attempts (this cell as target)
    ho_in_ext: np.ndarray  # incoming from external gNBs
    ho_in_cfra: np.ndarray  # contention-free incoming handovers
    rach_ded: np.ndarray  # RACH.PreambleDedCell = rint(ho_in_cfra / 60)
    pdcp_vol_dl_mbit: np.ndarray
    pdcp_vol_ul_mbit: np.ndarray
    # per neighbour relation (k, T), in the cell's neighbour order (C31); they sum to
    # ho_intra_req / ho_intra_succ
    ho_rel_req: np.ndarray
    ho_rel_succ: np.ndarray


@dataclass(frozen=True)
class Handovers:
    intra_req: np.ndarray  # (n, T) int, outgoing
    intra_succ: np.ndarray
    inter_req: np.ndarray
    inter_succ: np.ndarray
    in_intra: np.ndarray
    in_ext: np.ndarray
    in_cfra: np.ndarray
    rel_req: list[np.ndarray]  # per source cell (k, T): attempts to each neighbour
    rel_succ: list[np.ndarray]


def low_sinr(sinr_db: np.ndarray, m: ModelConfig) -> np.ndarray:
    """0..1 weight of poor radio conditions (the RRC failure sigmoid, ASSUMPTIONS.md C6)."""
    return 1.0 / (1.0 + np.exp(-(m.rrc_fail_sinr_ref_db - sinr_db) / m.rrc_fail_sinr_slope_db))


def load_term(util: np.ndarray, start: float) -> np.ndarray:
    """0 up to `start`, then linear to 1 at 100% PRB."""
    return np.clip((util - start) / (1.0 - start), 0.0, 1.0)


def handovers(
    conn: np.ndarray,
    sinr: np.ndarray,
    util_dl: np.ndarray,
    neighbours: list[list[int]],
    outage: np.ndarray,
    sleeping: np.ndarray,
    rate_per_conn_min: np.ndarray,
    m: ModelConfig,
    rngs: list[np.random.Generator],
    rel_fail_base: list[np.ndarray] | None = None,
) -> Handovers:
    """All arrays (n_cells, T). Targets are neighbours not in outage, chosen with equal
    probability; a handover to a sleeping target always fails.

    rel_fail_base: per source cell, the base failure probability of each relation (C32);
    None = m.ho_fail_base for every relation. The per-relation counts are the allocation and
    outcome draws the cell totals are made of (no extra draws)."""
    n, t = conn.shape
    z = np.zeros((n, t), dtype=np.int64)
    intra_req, intra_succ, inter_req, inter_succ = z.copy(), z.copy(), z.copy(), z.copy()
    in_intra, in_ext, in_cfra = z.copy(), z.copy(), z.copy()
    rel_req = [np.zeros((len(nb), t), dtype=np.int64) for nb in neighbours]
    rel_succ = [np.zeros((len(nb), t), dtype=np.int64) for nb in neighbours]
    load_fail = m.ho_fail_load_max * load_term(util_dl, m.ho_fail_load_start_util)
    for i in range(n):
        rng = rngs[i]
        lam = conn[i] * rate_per_conn_min[i]
        attempts = rng.poisson(lam)
        inter = rng.binomial(attempts, m.ho_inter_gnb_share)
        targets = neighbours[i]
        elig = ~outage[targets] if targets else np.zeros((0, t), dtype=bool)
        n_elig = elig.sum(axis=0)
        intra = np.where(n_elig > 0, attempts - inter, 0)  # nowhere to go: the UE stays
        radio_fail = m.ho_fail_low_sinr_extra * low_sinr(sinr[i], m)
        remaining, remaining_elig = intra.copy(), n_elig.copy()
        for k, j in enumerate(targets):
            p = np.where(remaining_elig > 0, elig[k] / np.maximum(remaining_elig, 1), 0.0)
            alloc = rng.binomial(remaining, p)
            remaining -= alloc
            remaining_elig -= elig[k]
            if rel_fail_base is None:
                p_fail = np.where(sleeping[j], 1.0, m.ho_fail_base + load_fail[j] + radio_fail)
            else:
                p_rel = np.minimum(rel_fail_base[i][k] + load_fail[j] + radio_fail, 1.0)
                p_fail = np.where(sleeping[j], 1.0, p_rel)
            succ = rng.binomial(alloc, 1.0 - p_fail)
            intra_succ[i] += succ
            rel_req[i][k] = alloc
            rel_succ[i][k] = succ
            in_intra[j] += alloc
        intra_req[i] = intra
        inter_req[i] = inter
        inter_succ[i] = rng.binomial(inter, 1.0 - (m.ho_fail_base + radio_fail))
        in_ext[i] = rng.poisson(lam * m.ho_inter_gnb_share)  # symmetric exchange with outside
    for j in range(n):
        in_cfra[j] = rngs[j].binomial(in_intra[j] + in_ext[j], m.ho_cfra_share)
    return Handovers(
        intra_req, intra_succ, inter_req, inter_succ, in_intra, in_ext, in_cfra, rel_req, rel_succ
    )


def outage_bursts(
    faults,
    day_base: int,
    pre_active: np.ndarray,
    pre_conn: np.ndarray,
    neighbours: list[list[int]],
    outage: np.ndarray,
    sleeping: np.ndarray,
    pos_of: dict[str, int],
    m: ModelConfig,
) -> tuple[np.ndarray, np.ndarray]:
    """(abnormal DRB releases, re-establishment attempts) added at each outage start minute.

    The outage cell releases its active DRBs (active UEs x DRBs per UE it would have had);
    reestab_outage_share of its RRC-connected UEs re-establish on the neighbours that are in
    service (not in outage, not sleeping), split equally, the remainder to the first ones in
    neighbour order. Deterministic: no random draws.
    """
    rel = np.zeros(pre_active.shape, dtype=np.int64)
    reest = np.zeros(pre_active.shape, dtype=np.int64)
    for f in faults:
        if f.type != "cell_outage" or not (day_base <= f.start_min < day_base + rel.shape[1]):
            continue
        s = f.start_min - day_base
        o = pos_of[f.cells[0]]
        rel[o, s] += int(np.rint(pre_active[o, s] * m.drbs_per_context))
        nbrs = [j for j in neighbours[o] if not (outage[j, s] or sleeping[j, s])]
        if not nbrs:
            continue
        total = int(np.rint(m.reestab_outage_share * pre_conn[o, s]))
        base, extra = divmod(total, len(nbrs))
        for k, j in enumerate(nbrs):
            reest[j, s] += base + (1 if k < extra else 0)
    return rel, reest


def cell_cu(
    rrc_succ: np.ndarray,
    active: np.ndarray,
    conn: np.ndarray,
    sinr: np.ndarray,
    util_dl: np.ndarray,
    vol_dl_kbit: np.ndarray,
    vol_ul_kbit: np.ndarray,
    rel_burst: np.ndarray,
    reestab_burst: np.ndarray,
    ho: Handovers,
    i: int,
    m: ModelConfig,
    rng: np.random.Generator,
) -> CellCu:
    weak = low_sinr(sinr, m)
    uecntx_att = rng.binomial(rrc_succ, m.uecntx_per_rrc_setup)
    uecntx_succ = rng.binomial(uecntx_att, 1.0 - m.uecntx_fail)
    drb_att = uecntx_succ + rng.binomial(uecntx_succ, m.drbs_per_context - 1.0)
    cong = m.rrc_congestion_fail_max * load_term(util_dl, m.rrc_congestion_start_util)
    drb_succ = rng.binomial(drb_att, (1.0 - m.drb_fail_base) * (1.0 - cong))
    session = np.rint(active * m.drbs_per_context * 60.0).astype(np.int64)
    drop_rate = m.drb_drop_per_session_s + m.drb_drop_low_sinr_extra_per_s * weak
    rel = rng.poisson(session * drop_rate) + rel_burst
    rlf = conn * (m.rlf_per_conn_hour + m.rlf_low_sinr_extra_per_conn_hour * weak) / 60.0
    reestab_att = rng.poisson(rlf) + reestab_burst
    reestab_succ = rng.binomial(reestab_att, m.reestab_success)
    with_ctx = rng.binomial(reestab_succ, m.reestab_with_context_share)
    return CellCu(
        uecntx_att=uecntx_att,
        uecntx_succ=uecntx_succ,
        drb_att=drb_att,
        drb_succ=drb_succ,
        drb_rel_act=rel,
        drb_session_s=session,
        reestab_att=reestab_att,
        reestab_succ_with=with_ctx,
        reestab_succ_without=reestab_succ - with_ctx,
        ho_intra_req=ho.intra_req[i],
        ho_intra_succ=ho.intra_succ[i],
        ho_inter_req=ho.inter_req[i],
        ho_inter_succ=ho.inter_succ[i],
        ho_in_intra=ho.in_intra[i],
        ho_in_ext=ho.in_ext[i],
        ho_in_cfra=ho.in_cfra[i],
        rach_ded=np.rint(ho.in_cfra[i] / 60.0).astype(np.int64),
        pdcp_vol_dl_mbit=np.rint(vol_dl_kbit / 1000.0).astype(np.int64),
        pdcp_vol_ul_mbit=np.rint(vol_ul_kbit / 1000.0).astype(np.int64),
        ho_rel_req=ho.rel_req[i],
        ho_rel_succ=ho.rel_succ[i],
    )


def check_cu(cell_id: str, c: CellCu) -> list[str]:
    problems = []
    pairs = (
        ("UECNTX.ConnEstab", c.uecntx_succ, c.uecntx_att),
        ("DRB.Estab", c.drb_succ, c.drb_att),
        ("MM.HoExeIntra", c.ho_intra_succ, c.ho_intra_req),
        ("MM.HoExeInter", c.ho_inter_succ, c.ho_inter_req),
    )
    for name, succ, att in pairs:
        if (succ > att).any():
            problems.append(f"{name}Succ > {name}Att/Req")
    if (c.reestab_succ_with + c.reestab_succ_without > c.reestab_att).any():
        problems.append("RRC.ReEstabSuccWith + Without > RRC.ReEstabAtt")
    if not np.array_equal(c.rach_ded, np.rint(c.ho_in_cfra / 60.0)):
        problems.append("RACH.PreambleDedCell != rint(VS.RACH.PreambleDedCellCnt / 60)")
    if (c.ho_in_cfra > c.ho_in_intra + c.ho_in_ext).any():
        problems.append("contention-free incoming HOs > incoming HOs")
    if (c.ho_rel_succ > c.ho_rel_req).any():
        problems.append("NRCellRelation MM.HoExeIntraSucc > MM.HoExeIntraReq")
    if not (
        np.array_equal(c.ho_rel_req.sum(axis=0), c.ho_intra_req)
        and np.array_equal(c.ho_rel_succ.sum(axis=0), c.ho_intra_succ)
    ):
        problems.append("per-relation handovers do not sum to the cell's MM.HoExeIntra*")
    arrays = (c.drb_rel_act, c.drb_session_s, c.reestab_att, c.pdcp_vol_dl_mbit, c.uecntx_att)
    if any((a < 0).any() for a in arrays):
        problems.append("negative CU counter")
    return [f"{cell_id}: {p}" for p in problems]
