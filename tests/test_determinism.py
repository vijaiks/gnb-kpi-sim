"""End-to-end properties: persona peaks in PRB output, determinism, independence of cells."""

import copy
import json
from dataclasses import fields

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.engine import Engine
from sim.topology import build_topology
from sim.traffic import TrafficGenerator

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())


def scenario(mutate=None):
    raw = copy.deepcopy(RAW)
    if mutate:
        mutate(raw)
    return parse_scenario(raw)


def simulate(scn, days: int = 1):
    """Return (topology, [(traffic_day, engine_results)] per day)."""
    topo = build_topology(scn)
    tg, eng = TrafficGenerator(scn, topo), Engine(scn, topo)
    out = []
    for d in range(days):
        t = tg.day(d)
        out.append((t, eng.day(t)))
    return topo, out


def records(scn, rops: int):
    topo, [(t, res)] = simulate(scn)
    it = RecordBuilder(scn, topo, "det").day(t, res)
    return [next(it) for _ in range(rops)]


def same_cell_output(a, b) -> bool:
    return all(np.array_equal(getattr(a, f.name), getattr(b, f.name)) for f in fields(a))


# --- persona peaks in the PRB output (what the Grafana heatmap shows) ---


@pytest.fixture(scope="module")
def week():
    return simulate(scenario(), days=7)


def weekday_hourly_prb(week, persona: str) -> np.ndarray:
    topo, days = week
    rows = [c.pos for c in topo.cells if c.persona == persona]
    sums, counts = np.zeros(24), np.zeros(24)
    for t, res in days:
        if t.grid.weekend.all():
            continue
        h = np.floor(t.grid.local_hour).astype(int)
        u = np.mean([res[i].util_dl for i in rows], axis=0)
        np.add.at(sums, h, u)
        np.add.at(counts, h, 1)
    return sums / counts


def test_business_prb_peak_09_to_11(week) -> None:
    h = weekday_hourly_prb(week, "business")
    assert h[9:12].max() >= 0.99 * h.max()  # D5: equal config peaks at 10:00 and 14:00


def test_residential_prb_peak_19_to_21(week) -> None:
    h = weekday_hourly_prb(week, "residential")
    assert 19 <= int(np.argmax(h)) <= 21


def cell_busy_hour_prb_pct(week) -> np.ndarray:
    """Per cell: max over local hours of the weekday-mean DL PRB% (as in sim.calibrate)."""
    topo, days = week
    sums, counts = np.zeros((len(topo.cells), 24)), np.zeros(24)
    for t, res in days:
        wd = ~t.grid.weekend
        h = np.floor(t.grid.local_hour).astype(int)[wd]
        np.add.at(counts, h, 1)
        for c in topo.cells:
            np.add.at(sums[c.pos], h, res[c.pos].util_dl[wd] * 100.0)
    return (sums / counts).max(axis=1)


def test_busy_hour_prb_spread_across_cells(week) -> None:
    # Calibration (ASSUMPTIONS.md): most cells 40-80% at their weekday busy hour, ~10% hot (>90%)
    v = cell_busy_hour_prb_pct(week)
    assert 45 < np.median(v) < 60
    assert ((v >= 40) & (v <= 80)).mean() > 0.5
    assert 0.05 <= (v > 90).mean() <= 0.2
    assert v.min() > 10  # no dead cells


def test_idle_floor_at_night(week) -> None:
    topo, days = week
    t, res = days[0]
    night = (t.grid.local_hour >= 3) & (t.grid.local_hour < 4)
    for c in topo.cells:
        assert res[c.pos].util_dl.min() >= 0.05  # common channels (idle_prb_floor)
        assert res[c.pos].util_dl[night].mean() < 0.3, c.cell_id


# --- determinism ---


def test_same_seed_identical_records() -> None:
    assert records(scenario(), 90) == records(scenario(), 90)


def test_different_seed_different_records() -> None:
    other = scenario(lambda d: d["run"].__setitem__("seed", 43))
    assert records(scenario(), 5) != records(other, 5)


def test_multi_day_runs_are_identical() -> None:
    _, a = simulate(scenario(), days=2)
    _, b = simulate(scenario(), days=2)
    for (_, ra), (_, rb) in zip(a, b, strict=True):
        assert all(same_cell_output(x, y) for x, y in zip(ra, rb, strict=True))


# --- adding a cell (D4) ---


def _add_gnb(raw):
    raw["gnbs"].append(
        {
            "gnb_id": 1999,
            "name": "gNB-Extra",
            "cell_groups": [{"group_id": "x", "count": 1, "persona": "rural", "carrier": "n28_20"}],
        }
    )


def test_new_gnb_cell_leaves_every_existing_record_identical() -> None:
    scn_a, scn_b = scenario(), scenario(_add_gnb)
    a, b = records(scn_a, 30), records(scn_b, 30)
    for rop_a, rop_b in zip(a, b, strict=True):
        assert rop_b[: len(rop_a)] == rop_a  # existing cells come first, byte-identical
        assert len(rop_b) == len(rop_a) + 2  # plus the new cell's DU and CU records


def test_growing_a_group_only_changes_cells_whose_neighbours_change() -> None:
    def grow(raw):
        raw["gnbs"][0]["cell_groups"][0]["count"] += 1  # dt-business 30 -> 31

    topo_a, [(_, res_a)] = simulate(scenario())
    topo_b, [(_, res_b)] = simulate(scenario(grow))
    ida, idb = topo_a.by_id(), topo_b.by_id()

    def stable(cell_id: str) -> bool:
        """Same group in both topologies (so same persona, carrier and RNG identity)."""
        return cell_id in idb and idb[cell_id].group_id == ida[cell_id].group_id

    unchanged: list[str] = []
    for c in topo_a.cells:
        if not stable(c.cell_id):
            continue
        cb = idb[c.cell_id]
        nbrs_same = c.neighbours == cb.neighbours and all(stable(n) for n in c.neighbours)
        if nbrs_same:
            assert same_cell_output(res_a[c.pos], res_b[cb.pos]), c.cell_id
            unchanged.append(c.cell_id)
    # No cross-gNB neighbours: every cell of the other gNBs is untouched and identical.
    others = [c.cell_id for c in topo_a.cells if c.gnb_id != 1001]
    assert set(others) <= set(unchanged)
    # Inside gNB 1001 the later cells are renumbered and the proportional cross-group mapping of
    # dt-business changes, so only some keep their neighbour set; those must be identical too.
    assert any(cid.startswith("gnb1001-") for cid in unchanged)
