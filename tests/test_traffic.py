import copy
import json
from datetime import UTC, date, datetime

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.rng import Purpose, cell_stream
from sim.topology import build_topology
from sim.traffic import TrafficGenerator
from sim.traffic.noise import Ar1LogNoise, ar1_path
from sim.traffic.profile import day_factor, profile_level, time_grid

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())


def scenario(mutate=None):
    raw = copy.deepcopy(RAW)
    if mutate:
        mutate(raw)
    return parse_scenario(raw)


@pytest.fixture(scope="module")
def week():
    """7 days of traffic for scenario 1 (shared by the shape tests)."""
    scn = scenario()
    topo = build_topology(scn)
    gen = TrafficGenerator(scn, topo)
    days = [gen.day(d) for d in range(7)]
    return scn, topo, days


def hourly_mean_by_persona(topo, days, persona: str) -> np.ndarray:
    rows = [c.pos for c in topo.cells if c.persona == persona]
    sums, counts = np.zeros(24), np.zeros(24)
    for d in days:
        hours = np.floor(d.grid.local_hour).astype(int)
        load = d.offered_dl_mbps[rows].mean(axis=0)
        np.add.at(sums, hours, load)
        np.add.at(counts, hours, 1)
    return sums / counts


# --- profile shape -----------------------------------------------------------------------------


def test_business_peak_in_morning_window(week) -> None:
    _, topo, days = week
    h = hourly_mean_by_persona(topo, days, "business")
    # D5: business has equal peaks at 10:00 and 14:00 in config, so require that the best hour
    # in 09:00-11:00 is within 1% of the day's maximum rather than a strict argmax.
    assert h[9:12].max() >= 0.99 * h.max()
    assert h[2:5].max() < 0.2 * h.max()  # quiet at night


def test_residential_peak_in_evening(week) -> None:
    _, topo, days = week
    h = hourly_mean_by_persona(topo, days, "residential")
    assert 19 <= int(np.argmax(h)) <= 21


def test_hour_centres_reproduce_config_values() -> None:
    prof = RAW["personas"]["residential"]["diurnal_profile"]
    centres = np.arange(24) + 0.5
    assert np.allclose(profile_level(prof, centres), prof)
    # midnight wraps between 23:30 and 00:30
    assert profile_level(prof, np.array([0.0]))[0] == pytest.approx((prof[23] + prof[0]) / 2)


# --- calendar and local time -------------------------------------------------------------------


def test_weekend_and_holiday_flags() -> None:
    # Local days in Los Angeles; start at local midnight (08:00 UTC)
    start = datetime(2026, 1, 9, 8, tzinfo=UTC)  # Fri 2026-01-09 00:00 PST
    grid = time_grid(start, 4 * 1440, "America/Los_Angeles", [date(2026, 1, 12)])
    per_day = grid.weekend.reshape(4, 1440)
    assert per_day.all(axis=1).tolist() == [False, True, True, True]  # Fri, Sat, Sun, holiday Mon
    assert per_day.any(axis=1).tolist() == [False, True, True, True]


def test_day_factor() -> None:
    assert day_factor(np.array([True, False]), 0.35).tolist() == [0.35, 1.0]


def test_local_hour_follows_dst() -> None:
    # 2026-03-08 is the US spring-forward day: 10:00 UTC is 03:00 PDT (UTC-7), not 02:00
    grid = time_grid(datetime(2026, 3, 8, 9, tzinfo=UTC), 120, "America/Los_Angeles", [])
    assert grid.local_hour[0] == 1.0  # 09:00 UTC = 01:00 PST
    assert grid.local_hour[60] == 3.0  # 10:00 UTC = 03:00 PDT


# --- noise -------------------------------------------------------------------------------------


def test_ar1_path() -> None:
    assert ar1_path(1.0, np.array([0.0, 1.0]), 0.5).tolist() == [0.5, 1.25]


def test_noise_statistics() -> None:
    sigma, phi = 0.08, 0.95
    noise = Ar1LogNoise(np.random.default_rng(1), sigma, phi)
    x = noise.next(400_000)
    z = np.log(x)
    assert x.mean() == pytest.approx(1.0, abs=0.01)
    assert z.std() == pytest.approx(sigma, rel=0.05)
    lag1 = np.corrcoef(z[:-1], z[1:])[0, 1]
    assert lag1 == pytest.approx(phi, abs=0.01)  # correlated minutes, not white jitter


def test_noise_chunking_does_not_change_the_path() -> None:
    a = Ar1LogNoise(cell_stream(42, 1001, 1, Purpose.TRAFFIC), 0.08, 0.95)
    b = Ar1LogNoise(cell_stream(42, 1001, 1, Purpose.TRAFFIC), 0.08, 0.95)
    whole = a.next(3 * 1440)
    parts = np.concatenate([b.next(1440) for _ in range(3)])
    assert np.array_equal(whole, parts)


# --- determinism and independence ----------------------------------------------------------------


def one_day(scn):
    topo = build_topology(scn)
    return topo, TrafficGenerator(scn, topo).day(0)


def test_same_seed_identical_different_seed_differs() -> None:
    _, a = one_day(scenario())
    _, b = one_day(scenario())
    _, c = one_day(scenario(lambda d: d["run"].__setitem__("seed", 43)))
    assert np.array_equal(a.active_ues, b.active_ues)
    assert not np.array_equal(a.active_ues, c.active_ues)


def _add_gnb(raw):
    raw["gnbs"].append(
        {
            "gnb_id": 1999,
            "name": "gNB-Extra",
            "cell_groups": [{"group_id": "x", "count": 1, "persona": "rural", "carrier": "n28_20"}],
        }
    )


def _grow_group(raw):
    raw["gnbs"][0]["cell_groups"][0]["count"] += 1  # dt-business 30 -> 31


@pytest.mark.parametrize("mutate", [_add_gnb, _grow_group], ids=["new-gnb", "grow-group"])
def test_adding_a_cell_keeps_existing_traffic(mutate) -> None:
    topo_a, a = one_day(scenario())
    topo_b, b = one_day(scenario(mutate))
    pos_b = {c.cell_id: c.pos for c in topo_b.cells}
    # A cell's identity is its cell ID (gnb_id + index). Growing a group renumbers the cells after
    # it, so compare cells whose ID still has the same group (and therefore the same persona).
    compared = 0
    for c in topo_a.cells:
        cb = topo_b.cells[pos_b[c.cell_id]]
        if cb.group_id == c.group_id:
            assert np.array_equal(a.active_ues[c.pos], b.active_ues[cb.pos]), c.cell_id
            compared += 1
    # Growing dt-business moves the boundary IDs c031 (station -> business) and c043
    # (stadium -> station); every other existing cell must be compared and identical.
    assert compared >= len(topo_a.cells) - 2


# --- RRC-connected per active UE (ASSUMPTIONS.md C3) ---


def test_conn_ratio_higher_at_night_than_at_busy_hour() -> None:
    scn = scenario()
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)  # Monday
    boost = scn.engine.model.rrc_conn_night_boost
    hours = t.grid.local_hour
    for persona, p in scn.personas.items():
        rows = [c.pos for c in topo.cells if c.persona == persona]
        r = t.conn_ratio[rows]
        busy = int(np.argmax(p.diurnal_profile))
        quiet = int(np.argmin(p.diurnal_profile))
        at_busy = r[:, (hours >= busy) & (hours < busy + 1)].mean()
        at_quiet = r[:, (hours >= quiet) & (hours < quiet + 1)].mean()
        assert at_busy == pytest.approx(p.rrc_conn_per_active_ue, rel=0.08), persona
        assert at_quiet > at_busy * (1 + 0.5 * boost), persona


def test_conn_ratio_noise_has_mean_one() -> None:
    scn = scenario()
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)
    boost = scn.engine.model.rrc_conn_night_boost
    for c in topo.cells[:20]:
        p = scn.personas[c.persona]
        shape = profile_level(p.diurnal_profile, t.grid.local_hour) / max(p.diurnal_profile)
        expected = p.rrc_conn_per_active_ue * (1 + boost * (1 - shape))
        assert (t.conn_ratio[c.pos] / expected).mean() == pytest.approx(1.0, abs=0.03)
