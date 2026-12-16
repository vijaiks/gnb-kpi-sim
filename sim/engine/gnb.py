"""gNB-level engine output: GNBCUUPFunction (PDCP SDU delay) and PEE (power, energy).

Pure functions of the cell results, no random draws (ASSUMPTIONS.md P1-P4, U1-U3):

- PEE: per second, gNB power = baseband + sum over its cells of the radio unit power, where a cell
  draws idle + (max - idle) x its DL PRB use in that second (the 60 one-second samples behind
  RRU.PrbTotDlDist), or its sleep power while in outage. Avg / Min / Max over the ROP; Energy =
  Avg x ROP seconds / 3.6e6 kWh.
- CU-UP: the DL PDCP queue drains into the gNB's DU cells through the transport. rho = DL demand
  (offered load up to the radio capacity) / transport share of the DL capacity, summed over the
  gNB's cells in service; delay = queue_delay(base, rho, rho_max). SDUs = PDCP volume / SDU size.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.config.models import ModelConfig, PowerModel
from sim.engine.model import queue_delay

KWH_J = 3.6e6


@dataclass(frozen=True)
class GnbMinutes:
    """Engine output for one gNB over T minutes."""

    gnb_id: int
    pdcp_sdus: np.ndarray  # int, VS.PdcpSduNbrDl
    pdcp_delay: np.ndarray  # DRB.PdcpSduDelayDl, 0.1 ms; NaN when there are no SDUs
    rho: np.ndarray  # CU-UP DL queue load (before the rho_max limit)
    power_avg: np.ndarray  # PEE.AvgPower, W (0.1 W)
    power_min: np.ndarray  # PEE.MinPower
    power_max: np.ndarray  # PEE.MaxPower
    energy_kwh: np.ndarray  # PEE.Energy = power_avg x gran / 3.6e6


def cell_power_s(samples: np.ndarray, outage: np.ndarray, pm: PowerModel) -> np.ndarray:
    """(T, 60) input power in W of one cell's radio unit per second."""
    p = pm.idle + (pm.max - pm.idle) * samples
    return np.where(outage[:, None], pm.sleep, p)


def energy_kwh(power_avg_w: np.ndarray, gran_s: int) -> np.ndarray:
    return power_avg_w * gran_s / KWH_J


def gnb_minutes(
    gnb_id: int,
    power_s: np.ndarray,
    dl_demand: np.ndarray,
    dl_transport: np.ndarray,
    pdcp_kbit: np.ndarray,
    m: ModelConfig,
    gran_s: int,
) -> GnbMinutes:
    """power_s: (T, 60) sum of the cells' per-second power (without baseband);
    dl_demand / dl_transport / pdcp_kbit: (T,) sums over the gNB's cells."""
    p = power_s + m.gnb_baseband_w
    avg = np.round(p.mean(axis=1), 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        rho = np.where(dl_transport > 0, dl_demand / dl_transport, 0.0)
    sdus = np.rint(pdcp_kbit / m.pdcp_sdu_kbit).astype(np.int64)
    delay = np.round(10.0 * queue_delay(m.pdcp_delay_base_ms, rho, m.queue_rho_max), 1)
    return GnbMinutes(
        gnb_id=gnb_id,
        pdcp_sdus=sdus,
        pdcp_delay=np.where(sdus > 0, delay, np.nan),
        rho=rho,
        power_avg=avg,
        power_min=np.round(p.min(axis=1), 1),
        power_max=np.round(p.max(axis=1), 1),
        energy_kwh=energy_kwh(avg, gran_s),
    )


def check_gnb(g: GnbMinutes, m: ModelConfig, gran_s: int, p_lo: float, p_hi: float) -> list[str]:
    """p_lo / p_hi: the gNB's power with every cell asleep / every cell at max (W)."""
    problems: list[str] = []
    if not ((g.power_min <= g.power_avg) & (g.power_avg <= g.power_max)).all():
        problems.append("PEE: not MinPower <= AvgPower <= MaxPower")
    if not np.array_equal(g.energy_kwh, energy_kwh(g.power_avg, gran_s)):
        problems.append("PEE.Energy != PEE.AvgPower x granularity / 3.6e6")
    if (g.power_min < np.round(p_lo, 1)).any() or (g.power_max > np.round(p_hi, 1)).any():
        problems.append("PEE power outside [all cells asleep, all cells at max]")
    if (g.pdcp_sdus < 0).any():
        problems.append("negative VS.PdcpSduNbrDl")
    if not np.array_equal(np.isnan(g.pdcp_delay), g.pdcp_sdus == 0):
        problems.append("DRB.PdcpSduDelayDl must be undefined exactly when VS.PdcpSduNbrDl = 0")
    d = g.pdcp_delay[g.pdcp_sdus > 0]
    lo = np.round(10.0 * m.pdcp_delay_base_ms, 1)
    hi = np.round(10.0 * m.pdcp_delay_base_ms / (1.0 - m.queue_rho_max), 1)
    if ((d < lo) | (d > hi)).any():
        problems.append("DRB.PdcpSduDelayDl outside [base, base / (1 - rho_max)]")
    return problems
