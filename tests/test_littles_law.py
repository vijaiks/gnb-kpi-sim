"""Little's law active UEs (ASSUMPTIONS.md L8, engine.active_ues = "littles_law")."""

from __future__ import annotations

import copy
import hashlib
import json

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.engine.model import abandoned_share, ue_stretch
from sim.pipeline import DayPipeline
from sim.tools.golden import canon
from sim.topology import build_topology
from sim.traffic.active_ues import session_samples
from tests.conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())

# Day-0 records (minutes 0-59, 600-719, 1200-1259) of scenario 1 with the v0.2.0 model
# (active_ues "traffic", relation variation off), relations stripped: the v0.2.0 output.
V020_DIGEST = "e1bd996a7df2cbb88f18d056279ca686f14cf79b2d93c637758bc3a10e392095"


def scenario(mode: str, relation_variation: bool = False):
    raw = copy.deepcopy(RAW)
    raw["engine"]["active_ues"] = mode
    raw["engine"]["relation_variation"]["enabled"] = relation_variation
    return parse_scenario(raw)


@pytest.fixture(scope="module")
def days():
    out = {}
    for mode in ("traffic", "littles_law"):
        scn = scenario(mode)
        topo = build_topology(scn)
        pipe = DayPipeline(scn, topo)
        out[mode] = (scn, topo, pipe, pipe.day(0))
    return out


def test_scenario_1_uses_littles_law() -> None:
    assert parse_scenario(RAW).engine.active_ues == "littles_law"


def test_traffic_is_the_default() -> None:
    raw = copy.deepcopy(RAW)
    raw["engine"].pop("active_ues")
    assert parse_scenario(raw).engine.active_ues == "traffic"


def test_stretch_is_processor_sharing_with_both_caps() -> None:
    rho = np.array([-0.1, 0.0, 0.5, 0.7, 0.75, 0.9, 0.95, 1.5])
    s = ue_stretch(rho, 0.95, 4.0)
    np.testing.assert_allclose(s, [1.0, 1.0, 2.0, 1 / 0.3, 4.0, 4.0, 4.0, 4.0])
    assert ue_stretch(np.array([0.9]), 0.95, 20.0)[0] == pytest.approx(10.0)
    assert ue_stretch(np.array([2.0]), 0.95, 100.0)[0] == pytest.approx(20.0)  # the rho cap


def test_only_the_load_above_the_reference_stretches() -> None:
    rho = np.array([0.0, 0.5, 0.7, 0.76, 0.8, 0.9, 1.2])
    s = ue_stretch(rho, 0.95, 1.5, rho_ref=0.7)
    np.testing.assert_allclose(s, [1.0, 1.0, 1.0, 1.25, 1.5, 1.5, 1.5])
    assert ue_stretch(np.array([0.9]), 0.95, 10.0, rho_ref=0.7)[0] == pytest.approx(3.0)


def test_scenario_1_stretch_settings() -> None:
    m = parse_scenario(RAW).engine.model
    assert (m.ue_stretch_rho_ref, m.ue_stretch_max, m.ue_stretch_rho_max) == (0.7, 1.5, 0.95)


def test_only_the_load_above_the_cap_abandons() -> None:
    offered = np.array([0.0, 50.0, 95.0, 100.0, 190.0, 1e9])
    cap = np.full(6, 100.0)
    a = abandoned_share(offered, cap, 0.95)
    np.testing.assert_allclose(a[:3], 0.0)
    assert a[3] == pytest.approx(0.05)
    assert a[4] == pytest.approx(0.5)
    assert 0.99 < a[5] <= 1.0
    np.testing.assert_allclose((offered * (1 - a))[3:], [95.0, 95.0, 95.0])  # served = the cap
    assert abandoned_share(np.array([10.0]), np.array([0.0]), 0.95)[0] == 1.0  # no capacity


def test_sampler_mean_is_arrivals_times_stretch() -> None:
    lam = np.full(1440, 20.0)
    stretch = np.where(np.arange(1440) < 720, 1.0, 3.0)
    x = session_samples(lam, 60.0, *_rngs(), stretch=stretch)
    assert x[60:720].mean() == pytest.approx(20.0, rel=0.03)
    assert x[780:].mean() == pytest.approx(60.0, rel=0.03)  # after the longer lifetimes settle


def test_stretch_one_draws_the_v020_samples() -> None:
    lam = np.abs(np.sin(np.arange(1440) / 200.0)) * 15.0
    a = session_samples(lam, 60.0, *_rngs())
    b = session_samples(lam, 60.0, *_rngs(), stretch=np.ones(1440))
    np.testing.assert_array_equal(a, b)


def _rngs() -> tuple[np.random.Generator, np.random.Generator]:
    return np.random.default_rng(7), np.random.default_rng(8)


def test_traffic_mode_reproduces_v020(days) -> None:
    scn, topo, _, d = days["traffic"]
    h = hashlib.sha256()
    for start, n in ((0, 60), (600, 120), (1200, 60)):
        it = RecordBuilder(scn, topo, "v020").day(d.traffic, d.results, d.gnbs, d.faults, start)
        for _ in range(n):
            for r in next(it):
                r = {k: v for k, v in r.items() if k != "relations"}
                h.update(json.dumps(canon(r), sort_keys=True, separators=(",", ":")).encode())
    assert h.hexdigest() == V020_DIGEST


def test_longer_sessions_raise_active_ues_not_arrivals_or_load(days) -> None:
    t = days["traffic"][3].results
    ll = days["littles_law"][3].results
    ues = [sum(r.active_ues.sum() for r in x) for x in (t, ll)]
    att = [sum(r.estab_att.sum() for r in x) for x in (t, ll)]
    prb = [np.mean([r.util_dl.mean() for r in x]) for x in (t, ll)]
    assert 1.02 < ues[1] / ues[0] < 1.15  # only the minutes above the reference load stretch
    assert att[1] == pytest.approx(att[0], rel=0.01)  # same arrivals
    assert prb[1] == pytest.approx(prb[0], rel=0.01)  # same carried load


def test_stretch_is_one_off_air_and_bounded(days) -> None:
    scn, _, pipe, d = days["littles_law"]
    s = pipe.engine.stretch(d.traffic, d.faults)
    m = scn.engine.model
    assert (s >= 1.0).all()
    assert (s <= m.ue_stretch_max).all()
    assert (s[d.faults.radio_off] == 1.0).all()


def test_abandonment_loses_traffic_but_releases_no_drb_abnormally(days) -> None:
    """Users who give up are released normally (inactivity), so the abnormal-release hazard per
    session second in the abandonment minutes stays that of the traffic model (C25, L8)."""
    t = days["traffic"][3].results
    ll = days["littles_law"][3].results
    share = np.stack([r.abandoned_share for r in ll])
    assert share.any()
    assert all(r.abandoned_share is None for r in t)
    sel = share > 0
    hazard = [
        np.stack([r.cu.drb_rel_act for r in x])[sel].sum()
        / np.stack([r.cu.drb_session_s for r in x])[sel].sum()
        for x in (t, ll)
    ]
    assert hazard[1] == pytest.approx(hazard[0], rel=0.1)
