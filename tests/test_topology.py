from collections import Counter

import numpy as np
import pytest

from sim.config import load_scenario
from sim.config.models import CellVariationConfig
from sim.topology import CellVariation, build_topology, cell_variations
from sim.topology.build import cross_group_neighbours, ring_neighbours
from sim.topology.variation import draw_variation

from .conftest import REPO_ROOT


@pytest.fixture(scope="module")
def scn():
    return load_scenario(REPO_ROOT / "config/scenario-1.v2.json")


@pytest.fixture(scope="module")
def topo(scn):
    return build_topology(scn)


def test_cell_count_matches_config(scn, topo) -> None:
    expected = sum(cg.count for g in scn.gnbs for cg in g.cell_groups)
    assert len(topo.cells) == expected
    assert len({c.cell_id for c in topo.cells}) == expected


def test_object_counts(scn, topo) -> None:
    classes = Counter(o.meas_obj_class for o in topo.objects)
    n_cells, n_gnbs = len(topo.cells), len(scn.gnbs)
    assert classes == {
        "NRCellDU": n_cells,
        "NRCellCU": n_cells,
        "GNBCUUPFunction": n_gnbs,
        "PEE": n_gnbs,
    }
    assert len({o.ldn for o in topo.objects}) == len(topo.objects)


def test_dn_and_cell_id_share_the_index(topo) -> None:
    c = next(c for c in topo.cells if c.cell_id == "gnb1001-c017")
    assert c.du_ldn == "ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU=17"
    assert c.cu_ldn == "ManagedElement=gnb1001,GNBCUCPFunction=1,NRCellCU=17"
    assert c.group_id == "dt-business" and c.persona == "business"


def test_index_contiguous_across_groups(topo) -> None:
    first_station = next(c for c in topo.cells if c.group_id == "dt-station")
    assert first_station.index == 31  # after 30 dt-business cells
    assert first_station.cell_id == "gnb1001-c031"


def test_gnb_level_dns(topo) -> None:
    ldns = {o.ldn for o in topo.gnb_objects}
    assert "ManagedElement=gnb1002,GNBCUUPFunction=1" in ldns
    assert "ManagedElement=gnb1003" in ldns


def test_order_is_deterministic(scn) -> None:
    assert build_topology(scn) == build_topology(scn)


def test_neighbour_limits(scn, topo) -> None:
    by_id = topo.by_id()
    nb = scn.neighbours
    for c in topo.cells:
        assert c.cell_id not in c.neighbours
        assert len(set(c.neighbours)) == len(c.neighbours)
        same = [n for n in c.neighbours if by_id[n].group_id == c.group_id]
        cross = [n for n in c.neighbours if by_id[n].group_id != c.group_id]
        assert len(same) <= nb.same_group_max
        assert len(cross) <= nb.cross_group_max
        assert all(by_id[n].gnb_id == c.gnb_id for n in c.neighbours)  # cross_gnb false


def test_ring_neighbours() -> None:
    assert ring_neighbours(0, 30, 6) == [1, 29, 2, 28, 3, 27]
    assert ring_neighbours(0, 3, 6) == [1, 2]  # small group: all others
    assert ring_neighbours(0, 1, 6) == []


def test_cross_group_neighbours() -> None:
    assert cross_group_neighbours(0, 30, 12, 2) == [0, 1]
    assert cross_group_neighbours(29, 30, 12, 2) == [11, 0]


# --- per-cell heterogeneity (ASSUMPTIONS.md L6, R11) ---


def test_cell_variation_is_fixed_by_seed_and_identity(scn, topo) -> None:
    a, b = cell_variations(scn, topo), cell_variations(scn, topo)
    assert a == b
    c = topo.cells[17]
    assert draw_variation(scn.run.seed, c, scn.engine.cell_variation) == a[c.pos]
    assert draw_variation(scn.run.seed + 1, c, scn.engine.cell_variation) != a[c.pos]


def test_cell_variation_distribution(scn, topo) -> None:
    v = cell_variations(scn, topo)
    load = np.array([x.load_mult for x in v])
    sinr = np.array([x.sinr_offset_db for x in v])
    assert (load > 0).all()
    assert abs(load.mean() - 1.0) < 0.08  # mean-1 lognormal
    assert 0.18 < np.log(load).std() < 0.32  # sigma 0.25
    assert abs(sinr.mean()) < 0.7 and 2.4 < sinr.std() < 3.6  # sd 3 dB


def test_cell_variation_can_be_switched_off(scn, topo) -> None:
    off = CellVariationConfig(load_sigma=0.0, sinr_offset_sd_db=0.0)
    for c in topo.cells[:5]:
        assert draw_variation(scn.run.seed, c, off) == CellVariation(1.0, 0.0)
