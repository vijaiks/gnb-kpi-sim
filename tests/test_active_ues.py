"""Integer active UEs (sim/traffic/active_ues.py, ASSUMPTIONS.md L7)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sim.traffic.active_ues import minute_stats, session_samples

TAU = 20.0


def rngs(seed: int = 1) -> tuple[np.random.Generator, np.random.Generator]:
    return np.random.default_rng([seed, 0]), np.random.default_rng([seed, 1])


def test_samples_are_integers_with_the_modelled_mean() -> None:
    lam = np.full(1440, 12.0)
    s = session_samples(lam, TAU, *rngs())
    assert s.shape == (1440, 60) and s.dtype.kind == "i" and (s >= 0).all()
    assert s.mean() == pytest.approx(12.0, rel=0.02)  # Little's law: arrivals x lifetime


def test_mean_is_zero_only_when_every_second_is_zero() -> None:
    st = minute_stats(session_samples(np.full(1440, 0.4), TAU, *rngs()), 0.6, rngs(2)[0])
    zero = st.mean_dl == 0
    assert zero.any() and (~zero).any()
    assert np.allclose(st.mean_dl * 60, np.round(st.mean_dl * 60))  # multiples of 1/60
    assert (st.max_dl >= st.mean_dl).all() and (st.max_ul >= st.mean_ul).all()
    assert (st.mean_ul <= st.mean_dl).all() and (st.mean_ul[zero] == 0).all()


def test_silent_minute_share_follows_the_process() -> None:
    """P(no session at any second of a minute) = exp(-lam) x exp(-lam x 60 / tau) for a
    stationary process (no session at the start, no arrival in the minute)."""
    lam = 0.5
    s = session_samples(np.full(20 * 1440, lam), TAU, *rngs(3))
    silent = (s.sum(axis=1) == 0).mean()
    assert silent == pytest.approx(math.exp(-lam * (1 + 60 / TAU)), rel=0.1)


def test_minutes_without_traffic_have_no_session() -> None:
    lam = np.full(1440, 30.0)
    lam[600:700] = 0  # outage or sleeping cell: the traffic model removed the load
    s = session_samples(lam, TAU, *rngs())
    assert (s[600:700] == 0).all()  # sessions running at 600 end there
    assert s[599].sum() > 0 and s[700:].mean() == pytest.approx(30, rel=0.05)


def test_a_later_change_never_changes_earlier_minutes() -> None:
    lam = np.full(1440, 25.0)
    changed = lam.copy()
    changed[900:] = np.linspace(0, 80, 540)  # a fault, then spillover-like extra load
    a = session_samples(lam, TAU, *rngs())
    b = session_samples(changed, TAU, *rngs())
    # a session counts only from its start on, so nothing from minute 900 on reaches back
    assert np.array_equal(a[:900], b[:900])
    assert not np.array_equal(a[900:], b[900:])


def test_ul_samples_are_a_share_of_the_dl_samples() -> None:
    dl = session_samples(np.full(1440, 20.0), TAU, *rngs())
    st = minute_stats(dl, 0.6, rngs(4)[0])
    assert st.mean_ul.mean() == pytest.approx(0.6 * st.mean_dl.mean(), rel=0.02)
