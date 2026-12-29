"""Integer active UEs: a per-second M/M/inf process per cell (ASSUMPTIONS.md L7).

The traffic model gives the mean number of active DL UEs per minute, lambda(t). Here that mean
drives an M/M/inf process: sessions arrive at rate lambda(t) / tau per second (Poisson, uniform
within their minute) and last Exp(tau) seconds, so by Little's law the stationary mean is
lambda. The process is sampled at every second (a session is active at second s when
start <= s < end), which gives 60 integer samples per ROP:

- DRB.MeanActiveUeDl = mean of the 60 samples (0 only when all are 0); DRB.MaxActiveUeDl = max.
- UL: each second Binomial(N_s, ul_active_ue_ratio) of the DL-active UEs also have UL data;
  DRB.MeanActiveUeUl / DRB.MaxActiveUeUl are the mean / max of those samples.

A minute with lambda = 0 (cell in outage or sleeping: the traffic model removed its load) ends
every session at its start, so such a cell has no active UE in that minute. Each run day starts
from a stationary draw (Poisson(lambda) sessions with Exp(tau) residual lifetimes) from the
day's own stream, so a day never depends on the day before.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from sim.config.models import Scenario
from sim.rng import Purpose, day_stream
from sim.topology.build import Topology
from sim.traffic.generate import TrafficDay

SECONDS_PER_MINUTE = 60


@dataclass(frozen=True)
class ActiveUeMinutes:
    """Per-minute statistics of one cell's per-second samples (arrays of n minutes)."""

    mean_dl: np.ndarray
    max_dl: np.ndarray  # int
    mean_ul: np.ndarray
    max_ul: np.ndarray  # int


def session_samples(
    lam: np.ndarray,
    tau_s: float,
    rng_n: np.random.Generator,
    rng_t: np.random.Generator,
    stretch: np.ndarray | None = None,
) -> np.ndarray:
    """Active DL sessions at each second of the day (int, n_minutes x 60), from the per-minute
    mean lam (>= 0).

    Two streams, so a change of lam from some minute on (a fault) never changes the samples of
    earlier minutes: rng_n draws the counts (initial sessions, then arrivals per minute, in
    minute order); rng_t draws one row of two uniforms per session in the same order (offset in
    its minute, lifetime by inverse CDF). Neither stream's position depends on later minutes.

    stretch (Little's law, ASSUMPTIONS.md L8): per-minute time-in-system factor. Arrivals stay
    at lam / tau_s per second; a session arriving in minute k lasts Exp(tau_s x stretch[k]), so
    the stationary mean is lam x stretch. None: no stretch (the v0.2.0 draws, unchanged)."""
    n_min = len(lam)
    n_s = n_min * SECONDS_PER_MINUTE
    dead = lam <= 0
    idx = np.where(dead, np.arange(n_min), n_min)
    nxt = np.append(np.minimum.accumulate(idx[::-1])[::-1], n_min)  # first dead minute >= k
    cut_after = nxt[1:] * SECONDS_PER_MINUTE  # sessions of minute k end by the next dead one

    s0 = 1.0 if stretch is None else float(stretch[0])
    n0 = int(rng_n.poisson(lam[0] if stretch is None else lam[0] * s0)) if not dead[0] else 0
    counts = rng_n.poisson(np.where(dead, 0.0, lam) * SECONDS_PER_MINUTE / tau_s)
    life0 = -(tau_s if stretch is None else tau_s * s0) * np.log1p(-rng_t.random(n0))
    minute = np.repeat(np.arange(n_min), counts)
    u = rng_t.random((len(minute), 2))
    start = minute * SECONDS_PER_MINUTE + u[:, 0] * SECONDS_PER_MINUTE
    tau_k = tau_s if stretch is None else tau_s * stretch[minute]
    end = np.minimum(start - tau_k * np.log1p(-u[:, 1]), cut_after[minute])

    end0 = np.minimum(life0, cut_after[0] if not dead[0] else 0)
    starts = np.concatenate([np.zeros(n0), start])
    ends = np.concatenate([end0, end])
    first = np.ceil(starts).astype(np.int64)  # active at s when start <= s < end
    stop = np.ceil(ends).astype(np.int64)
    keep = first < stop
    diff = np.bincount(first[keep], minlength=n_s + 1) - np.bincount(stop[keep], minlength=n_s + 1)
    return np.cumsum(diff[:n_s]).reshape(n_min, SECONDS_PER_MINUTE)


def minute_stats(dl: np.ndarray, ul_ratio: float, rng: np.random.Generator) -> ActiveUeMinutes:
    ul = rng.binomial(dl, ul_ratio)
    return ActiveUeMinutes(
        mean_dl=dl.mean(axis=1),
        max_dl=dl.max(axis=1),
        mean_ul=ul.mean(axis=1),
        max_ul=ul.max(axis=1),
    )


class ActiveUeSampler:
    """Replaces the traffic model's mean active UEs by the per-minute mean of integer samples.

    Offered DL / UL load scale with sampled / modelled UEs (the demand per active UE is
    unchanged), so a minute with no active UE offers no load."""

    def __init__(self, scn: Scenario, topo: Topology) -> None:
        self._seed = scn.run.seed
        self._cells = topo.cells
        self._tau = scn.engine.model.active_session_s
        self._ul_ratio = scn.engine.model.ul_active_ue_ratio

    def day(
        self, t: TrafficDay, index: int, stretch: np.ndarray | None = None
    ) -> tuple[TrafficDay, list[ActiveUeMinutes]]:
        """stretch (n_cells, minutes): Little's law time-in-system factors (L8); the sampled
        mean is then about lam x stretch, and the offered load still follows lam."""
        stats = []
        for c in self._cells:
            n = day_stream(self._seed, c.gnb_id, c.index, Purpose.ACTIVE_UES, index)
            tm = day_stream(self._seed, c.gnb_id, c.index, Purpose.ACTIVE_UES_TIMES, index)
            ul = day_stream(self._seed, c.gnb_id, c.index, Purpose.ACTIVE_UES_UL, index)
            st = None if stretch is None else stretch[c.pos]
            samples = session_samples(t.active_ues[c.pos], self._tau, n, tm, st)
            stats.append(minute_stats(samples, self._ul_ratio, ul))
        mean = np.stack([s.mean_dl for s in stats])
        lam = t.active_ues if stretch is None else t.active_ues * stretch
        scale = np.divide(mean, lam, out=np.zeros_like(mean), where=lam > 0)
        return (
            replace(
                t,
                active_ues=mean,
                offered_dl_mbps=t.offered_dl_mbps * scale,
                offered_ul_mbps=t.offered_ul_mbps * scale,
            ),
            stats,
        )
