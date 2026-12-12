"""Correlated multiplicative noise: AR(1) on the log scale."""

from __future__ import annotations

import math
from itertools import accumulate

import numpy as np


def ar1_path(z0: float, innovations: np.ndarray, phi: float) -> np.ndarray:
    """z[t] = phi * z[t-1] + innovations[t], starting from z[-1] = z0. Pure."""
    return np.fromiter(
        accumulate(innovations.tolist(), lambda z, e: phi * z + e, initial=z0),
        dtype=np.float64,
        count=len(innovations) + 1,
    )[1:]


class Ar1LogNoise:
    """Stateful per-cell noise. Stationary log-std = sigma; multiplier mean = 1.

    Innovations have std sigma*sqrt(1-phi^2), so the stationary std of z is sigma. The multiplier
    exp(z - sigma^2/2) has mean exactly 1 for a log-normal z. Successive calls continue the same
    path, so generating day by day equals generating the whole run at once.
    """

    def __init__(self, rng: np.random.Generator, sigma: float, phi: float) -> None:
        self._rng = rng
        self._sigma = sigma
        self._phi = phi
        self._innov_sd = sigma * math.sqrt(1.0 - phi * phi)
        self._z = float(rng.normal(0.0, sigma)) if sigma > 0 else 0.0

    def next(self, n: int) -> np.ndarray:
        if self._sigma == 0:
            return np.ones(n, dtype=np.float64)
        innov = self._rng.standard_normal(n) * self._innov_sd
        z = ar1_path(self._z, innov, self._phi)
        self._z = float(z[-1])
        return np.exp(z - 0.5 * self._sigma * self._sigma)
