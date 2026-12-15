"""Radio building blocks (pure functions): CQI mapping, spectral efficiency, rank, TDD split."""

from __future__ import annotations

import numpy as np

from sim.config.models import Carrier, ModelConfig

# 3GPP TS 38.214 CQI tables: spectral efficiency (bit/s/Hz per layer) for CQI 0..15.
# CQI 0 = out of range (no transmission).
SE_TABLES: dict[str, np.ndarray] = {
    # Table 5.2.2.1-2 (up to 64QAM)
    "64QAM": np.array(
        [
            0.0,
            0.1523,
            0.2344,
            0.3770,
            0.6016,
            0.8770,
            1.1758,
            1.4766,
            1.9141,
            2.4063,
            2.7305,
            3.3223,
            3.9023,
            4.5234,
            5.1152,
            5.5547,
        ]
    ),  # fmt: skip
    # Table 5.2.2.1-3 (up to 256QAM)
    "256QAM": np.array(
        [
            0.0,
            0.1523,
            0.3770,
            0.8770,
            1.4766,
            1.9141,
            2.4063,
            2.7305,
            3.3223,
            3.9023,
            4.5234,
            5.1152,
            5.5547,
            6.2266,
            6.9141,
            7.4063,
        ]
    ),  # fmt: skip
}
N_CQI = 16
SUBCARRIERS_PER_PRB = 12
SYMBOLS_PER_SLOT = 14


def cqi_thresholds(m: ModelConfig) -> np.ndarray:
    """SINR (dB) at which CQI 1..15 become usable at ~10% BLER (15 values, ascending)."""
    return m.cqi1_sinr_db + m.cqi_step_db * np.arange(15, dtype=np.float64)


def norm_cdf(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF, vectorised (Abramowitz & Stegun 7.1.26, |error| < 1.5e-7)."""
    z = np.abs(x) / np.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * z)
    poly = t * (
        0.254829592 + t * (-0.284496736 + t * (1.421413741 + t * (-1.453152027 + t * 1.061405429)))
    )
    erf = 1.0 - poly * np.exp(-z * z)
    return 0.5 * (1.0 + np.sign(x) * erf)


def cqi_probs(sinr_mean_db: np.ndarray, sinr_std_db: float, thresholds: np.ndarray) -> np.ndarray:
    """P(CQI = k), k = 0..15, when per-report SINR ~ N(mean, std). Shape (T, 16), rows sum to 1."""
    cdf = norm_cdf((thresholds[None, :] - sinr_mean_db[:, None]) / sinr_std_db)  # (T, 15)
    cdf = np.maximum.accumulate(cdf, axis=1)  # guard monotonicity of the approximation
    probs = np.empty((len(sinr_mean_db), N_CQI))
    probs[:, 0] = cdf[:, 0]
    probs[:, 1:15] = cdf[:, 1:] - cdf[:, :-1]
    probs[:, 15] = 1.0 - cdf[:, 14]
    np.clip(probs, 0.0, None, out=probs)
    probs /= probs.sum(axis=1, keepdims=True)
    return probs


def mean_spectral_efficiency(probs: np.ndarray, table: np.ndarray) -> np.ndarray:
    """Expected bit/s/Hz per layer over the CQI distribution (elementwise, no BLAS)."""
    return (probs * table[None, :]).sum(axis=1)


def rank(sinr_db: np.ndarray, max_layers: int, m: ModelConfig) -> np.ndarray:
    """Average MIMO rank: 1 + one layer per rank_db_per_layer above rank_sinr_offset_db."""
    return np.clip(1.0 + (sinr_db - m.rank_sinr_offset_db) / m.rank_db_per_layer, 1.0, max_layers)


def direction_fractions(carrier: Carrier, m: ModelConfig) -> tuple[float, float]:
    """Share of air time for DL and UL. FDD: (1, 1). TDD: from tdd_pattern and the S slot split."""
    if carrier.duplex == "FDD":
        return 1.0, 1.0
    pattern = carrier.tdd_pattern or ""
    s = m.special_slot_symbols
    dl = sum(1.0 if c == "D" else s.dl / SYMBOLS_PER_SLOT if c == "S" else 0.0 for c in pattern)
    ul = sum(1.0 if c == "U" else s.ul / SYMBOLS_PER_SLOT if c == "S" else 0.0 for c in pattern)
    return dl / len(pattern), ul / len(pattern)


def slots_per_second(scs_khz: int) -> float:
    return 1000.0 * scs_khz / 15.0


def capacity_mbps(
    max_prb: int,
    scs_khz: int,
    se: np.ndarray,
    rank_: np.ndarray,
    direction_fraction: float,
    overhead: float,
) -> np.ndarray:
    """Cell capacity when all PRBs are used: PRBs x REs/s x bit/s/Hz x layers x time share."""
    res_per_s = max_prb * SUBCARRIERS_PER_PRB * SYMBOLS_PER_SLOT * slots_per_second(scs_khz)
    return res_per_s * se * rank_ * direction_fraction * (1.0 - overhead) / 1e6


# TS 38.214 PDSCH MCS tables: (modulation order Qm, target code rate R x 1024) per MCS index.
# Spectral efficiency = Qm x R / 1024. The table follows the highest modulation of the SE model
# (carriers.*.max_mod_dl, see sim.config.models.MCS_TABLES).
MCS_TABLES_QM_R: dict[str, tuple[tuple[int, float], ...]] = {
    # Table 5.1.3.1-1 (up to 64QAM), MCS 0..28
    "64QAM": (
        (2, 120), (2, 157), (2, 193), (2, 251), (2, 308), (2, 379), (2, 449), (2, 526),
        (2, 602), (2, 679), (4, 340), (4, 378), (4, 434), (4, 490), (4, 553), (4, 616),
        (4, 658), (6, 438), (6, 466), (6, 517), (6, 567), (6, 616), (6, 666), (6, 719),
        (6, 772), (6, 822), (6, 873), (6, 910), (6, 948),
    ),
    # Table 5.1.3.1-2 (up to 256QAM), MCS 0..27
    "256QAM": (
        (2, 120), (2, 193), (2, 308), (2, 449), (2, 602), (4, 378), (4, 434), (4, 490),
        (4, 553), (4, 616), (4, 658), (6, 466), (6, 517), (6, 567), (6, 616), (6, 666),
        (6, 719), (6, 772), (6, 822), (6, 873), (8, 682.5), (8, 711), (8, 754), (8, 797),
        (8, 841), (8, 885), (8, 916.5), (8, 948),
    ),
}  # fmt: skip


def mcs_spectral_efficiency(max_mod: str) -> np.ndarray:
    return np.array([qm * r / 1024.0 for qm, r in MCS_TABLES_QM_R[max_mod]])


def mcs_thresholds(max_mod: str, m: ModelConfig) -> np.ndarray:
    """SINR (dB) at which MCS 1..N-1 become usable: the MCS spectral efficiency mapped onto the
    CQI SE -> SINR thresholds of the same modulation (linear interpolation; ASSUMPTIONS.md C14)."""
    se_cqi = SE_TABLES[max_mod][1:]  # CQI 1..15
    return np.interp(mcs_spectral_efficiency(max_mod)[1:], se_cqi, cqi_thresholds(m))


def interval_probs(sinr_mean_db: np.ndarray, sinr_std_db: float, thresholds: np.ndarray):
    """P(bin = k), k = 0..len(thresholds), per-report SINR ~ N(mean, std). Shape (T, n_bins)."""
    cdf = norm_cdf((thresholds[None, :] - sinr_mean_db[:, None]) / sinr_std_db)
    cdf = np.maximum.accumulate(cdf, axis=1)
    edges = np.concatenate([np.zeros((len(sinr_mean_db), 1)), cdf, np.ones((len(cdf), 1))], 1)
    probs = np.clip(np.diff(edges, axis=1), 0.0, None)
    return probs / probs.sum(axis=1, keepdims=True)
