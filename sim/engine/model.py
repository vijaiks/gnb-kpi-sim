"""Statistical engine for one cell over one block of minutes (pure, except for the given RNG).

All arrays are per minute, shape (T,). See sim/engine/ASSUMPTIONS.md for every formula.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from sim.config.models import Carrier, ModelConfig, Persona
from sim.engine import radio
from sim.engine.cu import CellCu

if TYPE_CHECKING:
    from sim.traffic.active_ues import ActiveUeMinutes


@dataclass(frozen=True)
class CellRadio:
    """Static radio parameters of a cell (from its persona and carrier)."""

    sinr_mean_db: float  # persona mean + the cell's fixed offset (ASSUMPTIONS.md R11)
    sinr_std_db: float
    max_prb: int
    idle_prb_floor: float
    scs_khz: int
    layers_dl: int
    layers_ul: int
    dl_fraction: float
    ul_fraction: float
    se_table: np.ndarray
    mcs_thresholds: np.ndarray  # SINR thresholds of MCS 1..N-1 (TS 38.214 5.1.3.1 table)

    @classmethod
    def from_config(
        cls, persona: Persona, carrier: Carrier, m: ModelConfig, sinr_offset_db: float = 0.0
    ) -> CellRadio:
        dl, ul = radio.direction_fractions(carrier, m)
        return cls(
            sinr_mean_db=persona.sinr_db.mean + sinr_offset_db,
            sinr_std_db=persona.sinr_db.std,
            max_prb=carrier.max_prb,
            idle_prb_floor=carrier.idle_prb_floor,
            scs_khz=carrier.scs_khz,
            layers_dl=carrier.max_layers_dl,
            layers_ul=carrier.max_layers_ul,
            dl_fraction=dl,
            ul_fraction=ul,
            se_table=radio.SE_TABLES[carrier.max_mod_dl],
            mcs_thresholds=radio.mcs_thresholds(carrier.max_mod_dl, m),
        )


@dataclass(frozen=True)
class CellFaults:
    """Per-minute fault effects on one cell (sim/faults/apply.py)."""

    outage: np.ndarray  # bool: no transmission (outage, or energy-saving sleep when es_sleep)
    sinr_drop_db: np.ndarray  # >= 0
    capacity_cap: np.ndarray  # (0, 1], 1 = no transport cap
    es_sleep: np.ndarray | None = None  # bool: energy-saving sleep (in outage, still available)

    @classmethod
    def none(cls, n: int) -> CellFaults:
        return cls(np.zeros(n, dtype=bool), np.zeros(n), np.ones(n))


@dataclass(frozen=True)
class CellMinutes:
    """Engine output for one cell over T minutes."""

    active_ues: np.ndarray  # mean active DL UEs (from traffic)
    sinr_db: np.ndarray  # mean DL SINR after interference
    util_dl: np.ndarray  # PRB utilisation 0..1
    util_ul: np.ndarray
    ue_thp_dl_kbps: np.ndarray
    ue_thp_ul_kbps: np.ndarray
    thp_vol_dl_kbit: np.ndarray  # TS 28.552 ThpVolDl: volume behind DRB.UEThpDl (C2a)
    thp_time_dl_ms: np.ndarray  # ThpTimeDl: so DRB.UEThpDl = ThpVolDl / ThpTimeDl
    thp_vol_ul_kbit: np.ndarray
    thp_time_ul_ms: np.ndarray
    conn_mean: np.ndarray
    conn_max: np.ndarray  # int
    estab_att: np.ndarray  # int
    estab_succ: np.ndarray  # int
    tb_tot_dl: np.ndarray  # int
    tb_err_dl: np.ndarray  # int
    tb_resid_dl: np.ndarray  # int
    cqi_counts: np.ndarray  # (T, 16) int
    # Phase 3
    outage: np.ndarray  # bool
    cell_avail_pct: np.ndarray  # CellAvailNRCellDU
    active_ues_ul: np.ndarray
    max_active_dl: np.ndarray  # int
    max_active_ul: np.ndarray  # int
    tb_tot_ul: np.ndarray  # int
    tb_err_ul: np.ndarray  # int
    tb_resid_ul: np.ndarray  # int
    pdsch_mcs: np.ndarray  # (T, n_mcs) int, sums to tb_tot_dl
    pusch_mcs: np.ndarray  # (T, n_mcs) int, sums to tb_tot_ul
    prb_dist: np.ndarray  # (T, 10) int, 60 one-second samples per available minute
    prb_sample_mean: np.ndarray  # mean of the samples (= util_dl exactly), NaN in outage
    rlc_delay: np.ndarray  # DRB.RlcSduDelayDl, 0.1 ms
    air_if_delay: np.ndarray  # DRB.AirIfDelayDl, 0.1 ms
    rach_a: np.ndarray  # int, preambles/s (mean over the ROP) = rint(rach_a_cnt / 60)
    rach_b: np.ndarray  # int
    rach_a_cnt: np.ndarray  # int, group A preambles in the ROP (VS.RACH.PreambleACellCnt)
    rach_b_cnt: np.ndarray  # int, group B preambles in the ROP
    dl_demand_mbps: np.ndarray  # offered DL up to the radio capacity, 0 in outage (CU-UP load)
    dl_transport_mbps: np.ndarray  # transport share of the DL capacity (cap x C), 0 in outage
    cu: CellCu | None = None  # NRCellCU counters and handovers (sim/engine/cu.py, cross-cell)
    # (T, 60) one-second DL PRB use; the Engine folds it into gNB power and then drops it
    prb_samples: np.ndarray | None = None
    es_sleep: np.ndarray | None = None  # bool: energy-saving sleep (VS.EsSleepTime); None: none
    # Little's law (L8): share of the minute's DL demand whose sessions abandoned; None: off
    abandoned_share: np.ndarray | None = None


# --- pure building blocks ------------------------------------------------------------------------


def link_capacity_mbps(
    sinr_db: np.ndarray, r: CellRadio, m: ModelConfig, *, uplink: bool
) -> tuple[np.ndarray, np.ndarray]:
    """(capacity in Mbit/s, CQI probabilities) for the given mean SINR."""
    probs = radio.cqi_probs(sinr_db, r.sinr_std_db, radio.cqi_thresholds(m))
    se = radio.mean_spectral_efficiency(probs, r.se_table)
    layers = r.layers_ul if uplink else r.layers_dl
    frac = r.ul_fraction if uplink else r.dl_fraction
    overhead = m.overhead_ul if uplink else m.overhead_dl
    rk = radio.rank(sinr_db, layers, m)
    return radio.capacity_mbps(r.max_prb, r.scs_khz, se, rk, frac, overhead), probs


def prb_utilisation(offered_mbps: np.ndarray, capacity: np.ndarray, floor: float) -> np.ndarray:
    """Share of PRBs in use: idle (common-channel) floor + offered/capacity, capped at 1."""
    return np.clip(floor + offered_mbps / capacity, 0.0, 1.0)


def nominal_utilisation(offered_dl: np.ndarray, r: CellRadio, m: ModelConfig) -> np.ndarray:
    """DL utilisation ignoring interference (used as the neighbours' load; avoids a cycle)."""
    sinr = np.full(len(offered_dl), r.sinr_mean_db)
    cap, _ = link_capacity_mbps(sinr, r, m, uplink=False)
    return prb_utilisation(offered_dl, cap, r.idle_prb_floor)


def interference_loss_db(u_nbr: np.ndarray, coupling: float, inr_full_load: float) -> np.ndarray:
    """SINR loss from neighbour load: 10*log10(1 + inr_full_load * coupling * u_nbr)."""
    return 10.0 * np.log10(1.0 + inr_full_load * coupling * u_nbr)


def ue_throughput_kbps(
    capacity: np.ndarray, offered: np.ndarray, active_ues: np.ndarray
) -> np.ndarray:
    """Processor sharing: C*(1-rho), never below a fair share C/active (rho = offered/C)."""
    rho = offered / capacity
    share = np.maximum(1.0 - rho, 1.0 / np.maximum(active_ues, 1.0))
    return capacity * share * 1000.0


def served_volume_kbit(util: np.ndarray, capacity: np.ndarray, floor: float, minutes: float = 1.0):
    """Data volume carried in the period: the PRB share above the idle floor times capacity."""
    return np.maximum(util - floor, 0.0) * capacity * 60.0 * minutes * 1000.0


def thp_time_ms(volume_kbit: np.ndarray, thp_kbps: np.ndarray) -> np.ndarray:
    """ThpTime such that ThpVol / ThpTime = DRB.UEThp (0 when nothing was sent)."""
    return np.where(thp_kbps > 0, volume_kbit / np.maximum(thp_kbps, 1e-9) * 1000.0, 0.0)


def rrc_success_probability(util_dl: np.ndarray, sinr_db: np.ndarray, m: ModelConfig) -> np.ndarray:
    """(1 - radio failure) x (1 - congestion failure).

    Radio failure: rrc_fail_base plus up to rrc_fail_low_sinr_extra at low SINR (sigmoid around
    rrc_fail_sinr_ref_db). Congestion failure: 0 until rrc_congestion_start_util, then linear up
    to rrc_congestion_fail_max at 100% PRB.
    """
    x_sinr = (m.rrc_fail_sinr_ref_db - sinr_db) / m.rrc_fail_sinr_slope_db
    radio_fail = m.rrc_fail_base + m.rrc_fail_low_sinr_extra / (1.0 + np.exp(-x_sinr))
    start = m.rrc_congestion_start_util
    x_cong = np.clip((util_dl - start) / (1.0 - start), 0.0, 1.0)
    return (1.0 - radio_fail) * (1.0 - m.rrc_congestion_fail_max * x_cong)


def initial_bler(sinr_db: np.ndarray, m: ModelConfig) -> np.ndarray:
    """Link adaptation holds bler_target; poor SINR adds up to bler_low_sinr_extra (sigmoid)."""
    x = (m.bler_sinr_ref_db - sinr_db) / m.bler_sinr_slope_db
    return m.bler_target + m.bler_low_sinr_extra / (1.0 + np.exp(-x))


PRB_DIST_BINS = 10
SAMPLES_PER_ROP = 60


def prb_second_samples(
    util: np.ndarray, sd: float, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray]:
    """60 one-second DL PRB utilisation samples per minute whose mean is exactly `util`.

    y ~ N(0, sd), centred per minute, then scaled by alpha <= 1 so util + alpha * y stays in
    [0, 1] (scaling keeps the mean). Returns (samples (T, 60), sample means (T,)).
    """
    y = rng.normal(0.0, sd, (len(util), SAMPLES_PER_ROP))
    y -= y.mean(axis=1, keepdims=True)
    lo, hi = y.min(axis=1), y.max(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        a_lo = np.where(lo < 0, util / -lo, np.inf)
        a_hi = np.where(hi > 0, (1.0 - util) / hi, np.inf)
    alpha = np.minimum(1.0, np.minimum(a_lo, a_hi))
    x = util[:, None] + alpha[:, None] * y
    return x, x.mean(axis=1)


def prb_histogram(samples: np.ndarray) -> np.ndarray:
    """Counts per 10% bin: [0,10), ..., [80,90), [90,100] (100% falls in the last bin)."""
    idx = np.minimum((samples * PRB_DIST_BINS).astype(np.int64), PRB_DIST_BINS - 1)
    rows = np.arange(len(samples))[:, None] * PRB_DIST_BINS
    flat = np.bincount((rows + idx).ravel(), minlength=len(samples) * PRB_DIST_BINS)
    return flat.reshape(len(samples), PRB_DIST_BINS)


def ue_stretch(
    rho: np.ndarray, rho_max: float, stretch_max: float, rho_ref: float = 0.0
) -> np.ndarray:
    """Time-in-system factor of a session under processor sharing (ASSUMPTIONS.md L8), relative
    to the reference load rho_ref at which the traffic model's active UEs already hold:
    (1 - rho_ref) / (1 - min(rho, rho_max)), at least 1 (at or below rho_ref) and at most
    stretch_max. rho_ref = 0: 1 / (1 - rho)."""
    s = (1.0 - rho_ref) / (1.0 - np.minimum(np.maximum(rho, 0.0), rho_max))
    return np.clip(s, 1.0, stretch_max)


def abandoned_share(offered: np.ndarray, capacity: np.ndarray, rho_max: float) -> np.ndarray:
    """Share of the offered load whose sessions abandon (L8): the load above rho_max x
    capacity, which the cell cannot carry. 0 where nothing is offered."""
    limit = rho_max * capacity
    with np.errstate(divide="ignore", invalid="ignore"):
        share = np.where(offered > limit, 1.0 - limit / offered, 0.0)
    return np.clip(np.nan_to_num(share), 0.0, 1.0)


def queue_delay(base: float, rho: np.ndarray, rho_max: float) -> np.ndarray:
    """M/M/1-like sojourn: base / (1 - rho), rho limited to rho_max (ASSUMPTIONS.md C17)."""
    return base / (1.0 - np.minimum(rho, rho_max))


def conn_max(conn_mean: np.ndarray, z: float) -> np.ndarray:
    """Peak RRC connections in the period: mean + z*sqrt(mean), rounded up."""
    return np.ceil(conn_mean + z * np.sqrt(conn_mean)).astype(np.int64)


# --- one cell ------------------------------------------------------------------------------------


def simulate_cell(
    r: CellRadio,
    m: ModelConfig,
    coupling: float,
    active_ues: np.ndarray,
    offered_dl: np.ndarray,
    offered_ul: np.ndarray,
    u_nbr: np.ndarray,
    rng: np.random.Generator,
    conn_ratio: np.ndarray | float,
    rng_p3: np.random.Generator,
    faults: CellFaults | None = None,
    ues: ActiveUeMinutes | None = None,
    stretch: np.ndarray | None = None,
) -> CellMinutes:
    """Engine for one cell. Random draws happen in a fixed order from the cell's own streams:
    the Phase 2 counters from `rng` (unchanged), the Phase 3 counters from `rng_p3`.

    Faults: SINR - sinr_drop_db; transport cap: served load <= cap x capacity (PRB use follows
    the served load, UE throughput uses the capped capacity); outage: every radio counter 0.
    ues: per-second integer samples behind active_ues (sim/traffic/active_ues.py): UL active
    UEs and the maxima come from them; without it (unit tests) the C-model formulas apply.
    stretch: Little's law (L8) time-in-system factor per minute; active_ues then already
    include it. RRC attempts follow the arrivals (connected UEs / stretch), and the DL load
    above ue_stretch_rho_max x capacity abandons (not served; UL in proportion). None:
    the traffic model's UEs (v0.2.0).
    """
    n = len(active_ues)
    fx = faults if faults is not None else CellFaults.none(n)
    out = fx.outage
    sinr = r.sinr_mean_db - interference_loss_db(u_nbr, coupling, m.inr_full_load)
    sinr = sinr - fx.sinr_drop_db

    cap_dl, probs_dl = link_capacity_mbps(sinr, r, m, uplink=False)
    sinr_ul = sinr - m.ul_sinr_offset_db
    cap_ul, _ = link_capacity_mbps(sinr_ul, r, m, uplink=True)
    eff_dl, eff_ul = cap_dl * fx.capacity_cap, cap_ul * fx.capacity_cap
    if stretch is None:
        aband = None
        served_dl = np.minimum(offered_dl, eff_dl)
        served_ul = np.minimum(offered_ul, eff_ul)
    else:
        aband = np.where(out, 0.0, abandoned_share(offered_dl, eff_dl, m.ue_stretch_rho_max))
        served_dl = np.minimum(offered_dl * (1.0 - aband), eff_dl)
        served_ul = np.minimum(offered_ul * (1.0 - aband), eff_ul)
    demand_dl = offered_dl if aband is None else offered_dl * (1.0 - aband)  # gNB transport demand
    util_dl = prb_utilisation(served_dl, cap_dl, r.idle_prb_floor)
    util_ul = prb_utilisation(served_ul, cap_ul, r.idle_prb_floor)
    util_dl = np.where(out, 0.0, util_dl)
    util_ul = np.where(out, 0.0, util_ul)

    conn_mean = active_ues * conn_ratio

    dl_slots_per_min = radio.slots_per_second(r.scs_khz) * 60.0 * r.dl_fraction
    tb_tot = np.rint(util_dl * dl_slots_per_min * np.minimum(active_ues, m.max_ue_per_slot)).astype(
        np.int64
    )
    bler = initial_bler(sinr, m)
    reports = np.ceil(active_ues * m.cqi_reports_per_ue_min).astype(np.int64)

    # Fixed draw order: attempts, successes, TB errors, residual errors, CQI reports.
    arriving = conn_mean if stretch is None else conn_mean / stretch  # Little: N = rate x time
    att = rng.poisson(arriving * 60.0 / m.rrc_session_s)
    succ = rng.binomial(att, rrc_success_probability(util_dl, sinr, m))
    err = rng.binomial(tb_tot, bler)
    resid = rng.binomial(err, bler**m.harq_residual_exponent)
    cqi = rng.multinomial(reports, probs_dl)

    thp_dl = np.where(out, 0.0, ue_throughput_kbps(eff_dl, offered_dl, active_ues))
    thp_ul = np.where(out, 0.0, ue_throughput_kbps(eff_ul, offered_ul, active_ues))
    vol_dl = served_volume_kbit(util_dl, cap_dl, r.idle_prb_floor)
    vol_ul = served_volume_kbit(util_ul, cap_ul, r.idle_prb_floor)

    # --- Phase 3 counters: own stream, fixed order: UL errors, UL residuals, PDSCH MCS,
    # PUSCH MCS, PRB samples.
    active_ul = ues.mean_ul if ues is not None else active_ues * m.ul_active_ue_ratio
    ul_slots_per_min = radio.slots_per_second(r.scs_khz) * 60.0 * r.ul_fraction
    tb_tot_ul = np.rint(
        util_ul * ul_slots_per_min * np.minimum(active_ul, m.max_ue_per_slot)
    ).astype(np.int64)
    bler_ul = initial_bler(sinr_ul, m)
    err_ul = rng_p3.binomial(tb_tot_ul, bler_ul)
    resid_ul = rng_p3.binomial(err_ul, bler_ul**m.harq_residual_exponent)
    pdsch = rng_p3.multinomial(tb_tot, radio.interval_probs(sinr, r.sinr_std_db, r.mcs_thresholds))
    pusch = rng_p3.multinomial(
        tb_tot_ul, radio.interval_probs(sinr_ul, r.sinr_std_db, r.mcs_thresholds)
    )
    samples, sample_mean = prb_second_samples(util_dl, m.prb_second_sd, rng_p3)
    prb_dist = np.where(out[:, None], 0, prb_histogram(samples))
    slot_ms = 15.0 / r.scs_khz
    rlc = np.where(out, 0.0, 10.0 * queue_delay(m.rlc_delay_base_ms, util_dl, m.queue_rho_max))
    air = np.where(out, 0.0, 10.0 * slot_ms * (m.air_if_delay_slots + bler * m.harq_rtt_slots))
    preambles = np.rint(att * m.rach_preambles_per_attempt).astype(np.int64)
    rach_b_cnt = np.rint(preambles * m.rach_group_b_share).astype(np.int64)
    rach_a_cnt = preambles - rach_b_cnt

    return CellMinutes(
        active_ues=active_ues,
        sinr_db=sinr,
        util_dl=util_dl,
        util_ul=util_ul,
        ue_thp_dl_kbps=thp_dl,
        ue_thp_ul_kbps=thp_ul,
        thp_vol_dl_kbit=vol_dl,
        thp_time_dl_ms=thp_time_ms(vol_dl, thp_dl),
        thp_vol_ul_kbit=vol_ul,
        thp_time_ul_ms=thp_time_ms(vol_ul, thp_ul),
        conn_mean=conn_mean,
        conn_max=conn_max(conn_mean, m.conn_max_z),
        estab_att=att,
        estab_succ=succ,
        tb_tot_dl=tb_tot,
        tb_err_dl=err,
        tb_resid_dl=resid,
        cqi_counts=cqi,
        outage=out,
        cell_avail_pct=np.where(out if fx.es_sleep is None else out & ~fx.es_sleep, 0.0, 100.0),
        active_ues_ul=active_ul,
        max_active_dl=ues.max_dl if ues is not None else conn_max(active_ues, m.active_max_z),
        max_active_ul=ues.max_ul if ues is not None else conn_max(active_ul, m.active_max_z),
        tb_tot_ul=tb_tot_ul,
        tb_err_ul=err_ul,
        tb_resid_ul=resid_ul,
        pdsch_mcs=pdsch,
        pusch_mcs=pusch,
        prb_dist=prb_dist,
        prb_sample_mean=np.where(out, np.nan, sample_mean),
        rlc_delay=rlc,
        air_if_delay=air,
        rach_a=np.rint(rach_a_cnt / 60.0).astype(np.int64),
        rach_b=np.rint(rach_b_cnt / 60.0).astype(np.int64),
        rach_a_cnt=rach_a_cnt,
        rach_b_cnt=rach_b_cnt,
        dl_demand_mbps=np.where(out, 0.0, np.minimum(demand_dl, cap_dl)),
        dl_transport_mbps=np.where(out, 0.0, eff_dl),
        prb_samples=samples,
        es_sleep=fx.es_sleep,
        abandoned_share=aband,
    )
