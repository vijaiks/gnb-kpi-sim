"""Statistical engine for one cell over one block of minutes (pure, except for the given RNG).

All arrays are per minute, shape (T,). See sim/engine/ASSUMPTIONS.md for every formula.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.config.models import Carrier, ModelConfig, Persona
from sim.engine import radio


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
        )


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
) -> CellMinutes:
    """Engine for one cell. Random draws happen in a fixed order from the cell's own stream."""
    sinr = r.sinr_mean_db - interference_loss_db(u_nbr, coupling, m.inr_full_load)

    cap_dl, probs_dl = link_capacity_mbps(sinr, r, m, uplink=False)
    cap_ul, _ = link_capacity_mbps(sinr - m.ul_sinr_offset_db, r, m, uplink=True)
    util_dl = prb_utilisation(offered_dl, cap_dl, r.idle_prb_floor)
    util_ul = prb_utilisation(offered_ul, cap_ul, r.idle_prb_floor)

    conn_mean = active_ues * conn_ratio

    dl_slots_per_min = radio.slots_per_second(r.scs_khz) * 60.0 * r.dl_fraction
    tb_tot = np.rint(util_dl * dl_slots_per_min * np.minimum(active_ues, m.max_ue_per_slot)).astype(
        np.int64
    )
    bler = initial_bler(sinr, m)
    reports = np.ceil(active_ues * m.cqi_reports_per_ue_min).astype(np.int64)

    # Fixed draw order: attempts, successes, TB errors, residual errors, CQI reports.
    att = rng.poisson(conn_mean * 60.0 / m.rrc_session_s)
    succ = rng.binomial(att, rrc_success_probability(util_dl, sinr, m))
    err = rng.binomial(tb_tot, bler)
    resid = rng.binomial(err, bler**m.harq_residual_exponent)
    cqi = rng.multinomial(reports, probs_dl)

    thp_dl = ue_throughput_kbps(cap_dl, offered_dl, active_ues)
    thp_ul = ue_throughput_kbps(cap_ul, offered_ul, active_ues)
    vol_dl = served_volume_kbit(util_dl, cap_dl, r.idle_prb_floor)
    vol_ul = served_volume_kbit(util_ul, cap_ul, r.idle_prb_floor)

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
    )
