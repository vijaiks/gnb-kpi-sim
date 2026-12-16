import math

import numpy as np
import pytest

from sim.config import load_scenario
from sim.engine import Engine, InvariantError
from sim.engine import radio as R
from sim.engine.day import check_invariants, neighbour_mean
from sim.engine.model import (
    CellRadio,
    conn_max,
    initial_bler,
    interference_loss_db,
    prb_utilisation,
    rrc_success_probability,
    simulate_cell,
    ue_throughput_kbps,
)
from sim.topology import build_topology, cell_variations
from sim.traffic import TrafficGenerator

from .conftest import REPO_ROOT


@pytest.fixture(scope="module")
def scn():
    return load_scenario(REPO_ROOT / "config/scenario-1.v2.json")


@pytest.fixture(scope="module")
def m(scn):
    return scn.engine.model


@pytest.fixture(scope="module")
def day(scn):
    """One simulated day for all cells: (topology, traffic, engine results)."""
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)
    return topo, t, Engine(scn, topo).day(t)


# --- radio building blocks -----------------------------------------------------------------------


def test_norm_cdf_accuracy() -> None:
    x = np.linspace(-6, 6, 241)
    exact = np.array([0.5 * (1 + math.erf(v / math.sqrt(2))) for v in x])
    assert np.abs(R.norm_cdf(x) - exact).max() < 2e-7


def test_cqi_probs_sum_to_one_and_shift_with_sinr(m) -> None:
    thr = R.cqi_thresholds(m)
    p = R.cqi_probs(np.array([0.0, 10.0, 20.0]), 6.0, thr)
    assert p.shape == (3, 16)
    assert np.allclose(p.sum(axis=1), 1.0) and (p >= 0).all()
    mean_cqi = p @ np.arange(16)
    assert mean_cqi[0] < mean_cqi[1] < mean_cqi[2]


def test_tdd_direction_fractions(scn, m) -> None:
    dl, ul = R.direction_fractions(scn.carriers["n78_100"], m)  # DDDSU with S = 10:2:2
    assert dl == pytest.approx((3 + 10 / 14) / 5)
    assert ul == pytest.approx((1 + 2 / 14) / 5)
    assert R.direction_fractions(scn.carriers["n28_20"], m) == (1.0, 1.0)


def test_peak_capacity_n78(m) -> None:
    # 273 PRB, 30 kHz, CQI 15 (7.4063 b/s/Hz), 4 layers, DL share 0.743, 14% overhead ~ 1.73 Gbit/s
    cap = R.capacity_mbps(273, 30, np.array([7.4063]), np.array([4.0]), (3 + 10 / 14) / 5, 0.14)
    assert cap[0] == pytest.approx(1730, rel=0.01)


def test_rank_bounds(m) -> None:
    r = R.rank(np.array([-10.0, 9.0, 40.0]), 4, m)
    assert r.tolist() == [1.0, 2.0, 4.0]


# --- engine formulas -----------------------------------------------------------------------------


def test_prb_utilisation_capped() -> None:
    u = prb_utilisation(np.array([0.0, 50.0, 500.0]), np.array([100.0] * 3), 0.01)
    assert u.tolist() == [0.01, 0.51, 1.0]


def test_interference_loss(scn, m) -> None:
    # coupling 0.25 with fully loaded neighbours costs 3 dB (inr_full_load = 4)
    loss = interference_loss_db(
        np.array([0.0, 1.0]), scn.engine.interference_coupling, m.inr_full_load
    )
    assert loss[0] == 0.0
    assert loss[1] == pytest.approx(3.01, abs=0.01)


def test_ue_throughput_processor_sharing() -> None:
    thp = ue_throughput_kbps(
        np.array([100.0, 100.0]), np.array([25.0, 400.0]), np.array([5.0, 20.0])
    )
    assert thp[0] == pytest.approx(75_000)  # C(1-rho) = 100 Mbit/s * 0.75
    assert thp[1] == pytest.approx(5_000)  # overloaded: fair share C/20


def test_rrc_success_falls_with_congestion(m) -> None:
    good = np.full(3, 30.0)  # high SINR: only the baseline radio failure remains
    p = rrc_success_probability(np.array([0.5, 0.85, 1.0]), good, m)
    assert p[0] == p[1] == pytest.approx(1.0 - m.rrc_fail_base, abs=1e-6)
    assert p[2] == pytest.approx((1.0 - m.rrc_fail_base) * (1.0 - m.rrc_congestion_fail_max))


def test_rrc_failure_rises_at_low_sinr(m) -> None:
    p = rrc_success_probability(np.zeros(3), np.array([30.0, 0.0, -20.0]), m)
    assert 1.0 - p[0] == pytest.approx(m.rrc_fail_base, abs=1e-6)  # baseline ~0.3%
    assert p[0] > p[1] > p[2]
    assert 1.0 - p[2] == pytest.approx(m.rrc_fail_base + m.rrc_fail_low_sinr_extra, abs=1e-4)


def test_idle_floor_without_traffic(scn) -> None:
    u = prb_utilisation(np.zeros(2), np.full(2, 500.0), scn.carriers["n78_100"].idle_prb_floor)
    assert (u == 0.05).all()


def test_ul_capacity_uses_ul_overhead(m) -> None:
    se, rk = np.array([2.0]), np.array([1.0])
    assert R.capacity_mbps(106, 15, se, rk, 1.0, m.overhead_ul)[0] / R.capacity_mbps(
        106, 15, se, rk, 1.0, m.overhead_dl
    )[0] == pytest.approx(0.92 / 0.86)


def test_bler_higher_at_low_sinr(m) -> None:
    b = initial_bler(np.array([20.0, 5.0, -5.0]), m)
    assert m.bler_target < b[0] < b[1] < b[2] < m.bler_target + m.bler_low_sinr_extra
    assert b[1] == pytest.approx(m.bler_target + m.bler_low_sinr_extra / 2)


def test_conn_max_at_least_mean() -> None:
    mean = np.array([0.0, 0.4, 100.0])
    assert (conn_max(mean, 2.0) >= mean).all()


def test_neighbour_mean() -> None:
    u0 = [np.array([0.2, 0.4]), np.array([0.6, 0.0]), np.array([1.0, 1.0])]
    assert neighbour_mean(u0, [0, 1], 2).tolist() == pytest.approx([0.4, 0.2])
    assert neighbour_mean(u0, [], 2).tolist() == [0.0, 0.0]


# --- invariants on a full simulated day ----------------------------------------------------------


def test_invariants_hold_for_a_day(day) -> None:
    topo, t, res = day
    for c in topo.cells:
        r = res[c.pos]
        assert ((r.util_dl >= 0) & (r.util_dl <= 1)).all()
        assert (r.estab_succ <= r.estab_att).all()
        assert ((r.tb_resid_dl <= r.tb_err_dl) & (r.tb_err_dl <= r.tb_tot_dl)).all()
        assert (r.conn_max >= r.conn_mean).all()
        assert (r.cqi_counts >= 0).all()
        assert (r.cqi_counts.sum(axis=1)[t.active_ues[c.pos] > 0] > 0).all()


def test_interference_lowers_sinr(day, scn) -> None:
    topo, _, res = day
    c = topo.cells[0]
    cell_mean = scn.personas[c.persona].sinr_db.mean + cell_variations(scn, topo)[0].sinr_offset_db
    assert (res[c.pos].sinr_db <= cell_mean + 1e-9).all()
    assert res[c.pos].sinr_db.min() < cell_mean - 0.5  # neighbours load up during the day


def test_check_invariants_rejects_bad_output(day) -> None:
    topo, t, res = day
    bad = res[0].__class__(**{**res[0].__dict__, "estab_succ": res[0].estab_att + 1})
    with pytest.raises(InvariantError, match="ConnEstabSucc"):
        check_invariants("x", bad, t.active_ues[0])


def test_simulate_cell_is_deterministic(scn, m) -> None:
    r = CellRadio.from_config(scn.personas["business"], scn.carriers["n78_100"], m)
    args = (np.full(60, 50.0), np.full(60, 100.0), np.full(60, 20.0), np.full(60, 0.5))

    def run():
        rngs = (np.random.default_rng(7), 2.0, np.random.default_rng(8))
        return simulate_cell(r, m, 0.25, *args, *rngs)

    a, b = run(), run()
    assert np.array_equal(a.cqi_counts, b.cqi_counts) and np.array_equal(a.tb_err_dl, b.tb_err_dl)


def test_invariants_catch_phase3_violations() -> None:
    import dataclasses

    from sim.config import load_scenario
    from sim.engine.day import InvariantError, check_invariants
    from sim.pipeline import DayPipeline
    from sim.topology import build_topology

    from .conftest import REPO_ROOT

    scn = load_scenario(REPO_ROOT / "config/scenario-1.v2.json")
    topo = build_topology(scn)
    res = DayPipeline(scn, topo).day(0).results[0]
    active = res.active_ues
    check_invariants("c", res, active)
    bad_mcs = res.pdsch_mcs.copy()
    bad_mcs[700, 3] += 1
    bad_dist = res.prb_dist.copy()
    bad_dist[700, 0] += 1
    bad_mean = res.prb_sample_mean.copy()
    bad_mean[700] += 0.01
    for field, value, msg in [
        ("pdsch_mcs", bad_mcs, "PDSCHMCSDist"),
        ("prb_dist", bad_dist, "60 samples"),
        ("prb_sample_mean", bad_mean, "RRU.PrbDl"),
        ("tb_err_ul", res.tb_tot_ul + 1, "UL TB"),
        ("rlc_delay", -res.rlc_delay - 1, "negative delay"),
        ("rach_a_cnt", res.rach_a_cnt + 30, r"rint\(VS.RACH.PreambleA/BCellCnt / 60\)"),
        ("rach_b", res.rach_b + 1, "RACH.PreambleA/BCell"),
    ]:
        with pytest.raises(InvariantError, match=msg):
            check_invariants("c", dataclasses.replace(res, **{field: value}), active)
