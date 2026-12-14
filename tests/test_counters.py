import copy
import json
from datetime import datetime, timedelta

import pytest

from sim.config import load_scenario, parse_scenario
from sim.counters import RecordBuilder, check_names_against_config
from sim.counters.nrcell import CU_COUNTERS, DU_COUNTERS, DU_DISTS, DU_VENDOR
from sim.engine import Engine
from sim.topology import build_topology
from sim.traffic import TrafficGenerator

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"


@pytest.fixture(scope="module")
def first_hour():
    scn = load_scenario(CONFIG)
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)
    res = Engine(scn, topo).day(t)
    rops = RecordBuilder(scn, topo, "test-run").day(t, res)
    return scn, topo, [next(rops) for _ in range(60)]


def test_two_records_per_cell_per_rop(first_hour) -> None:
    _, topo, rops = first_hour
    assert all(len(r) == 2 * len(topo.cells) for r in rops)
    classes = [rec["meas_obj_class"] for rec in rops[0]]
    assert classes[:2] == ["NRCellDU", "NRCellCU"]


def test_counter_sets(first_hour) -> None:
    _, _, rops = first_hour
    du, cu = rops[0][0], rops[0][1]
    assert set(du["measurements"]) == set(DU_COUNTERS + DU_DISTS)
    assert set(cu["measurements"]) == set(CU_COUNTERS)
    assert len(du["measurements"]["CARR.WBCQIDist"]) == 16
    assert set(du["vendor_ext"]) == set(DU_VENDOR) and "vendor_ext" not in cu


def test_timestamps_are_utc_with_offset(first_hour) -> None:
    _, _, rops = first_hour
    rec = rops[0][0]
    assert rec["begin_time"] == "2026-01-05T08:00:00+00:00"  # local midnight PST
    b, e = datetime.fromisoformat(rec["begin_time"]), datetime.fromisoformat(rec["end_time"])
    assert e - b == timedelta(seconds=60)
    assert rops[1][0]["begin_time"] == "2026-01-05T08:01:00+00:00"


def test_counter_relationships(first_hour) -> None:
    _, _, rops = first_hour
    for rop in rops:
        for rec in rop:
            m = rec["measurements"]
            if rec["meas_obj_class"] == "NRCellDU":
                assert 0 <= m["RRU.PrbTotDl"] <= 100 and 0 <= m["RRU.PrbTotUl"] <= 100
                expected = 100 * m["RRU.PrbUsedDl"] / m["RRU.PrbAvailDl"]
                assert m["RRU.PrbTotDl"] == pytest.approx(expected, abs=0.01)
                assert m["TB.ResidualErrNbrDl"] <= m["TB.ErrTotalNbrDl"] <= m["TB.TotNbrDl"]
                assert min(m["CARR.WBCQIDist"]) >= 0
                assert m["DRB.MeanActiveUeDl"] >= 0
            else:
                assert m["RRC.ConnEstabSucc"] <= m["RRC.ConnEstabAtt"]
                assert m["RRC.ConnMax"] >= m["RRC.ConnMean"]


def test_rrc_connections_per_active_ue_in_model_range(first_hour) -> None:
    # Night (first hour = local 00:00-01:00): ratio between base and base x (1 + boost), +- noise
    scn, _, rops = first_hour
    boost = scn.engine.model.rrc_conn_night_boost
    for rop in rops:
        for du, cu in zip(rop[::2], rop[1::2], strict=True):
            assert du["cell_id"] == cu["cell_id"]
            base = scn.personas[du["persona"]].rrc_conn_per_active_ue
            ratio = cu["measurements"]["RRC.ConnMean"] / du["measurements"]["DRB.MeanActiveUeDl"]
            assert 0.8 * base < ratio < 1.25 * base * (1 + boost)


def test_prb_avail_from_carrier(first_hour) -> None:
    scn, topo, rops = first_hour
    for c, du in zip(topo.cells, rops[0][::2], strict=True):
        assert du["measurements"]["RRU.PrbAvailDl"] == scn.carriers[c.carrier].max_prb


def test_names_and_units_checked_against_config() -> None:
    raw = json.loads(CONFIG.read_text())
    bad = copy.deepcopy(raw)
    bad["pm"]["phase_v1_ran"]["NRCellDU"] = [
        m for m in bad["pm"]["phase_v1_ran"]["NRCellDU"] if m["name"] != "RRU.PrbTotDl"
    ]
    with pytest.raises(KeyError, match="RRU.PrbTotDl"):
        check_names_against_config(parse_scenario(bad))
    bad = copy.deepcopy(raw)
    bad["pm"]["phase_v1_ran"]["NRCellDU"][0]["unit"] = "PRBs (max)"
    with pytest.raises(ValueError, match="unit"):
        check_names_against_config(parse_scenario(bad))


def test_throughput_equals_volume_over_time(first_hour) -> None:
    # DRB.UEThpDl = ThpVolDl / ThpTimeDl (TS 28.552 5.1.1.3.1), so rollups can use sum/sum
    _, _, rops = first_hour
    for rop in rops[::10]:
        for du in rop[::2]:
            v, m = du["vendor_ext"], du["measurements"]
            for d in ("Dl", "Ul"):
                assert v[f"VS.ThpVol{d}"] >= 0 and v[f"VS.ThpTime{d}"] >= 0
                if v[f"VS.ThpTime{d}"] > 1:
                    thp = v[f"VS.ThpVol{d}"] / v[f"VS.ThpTime{d}"] * 1000.0
                    assert thp == pytest.approx(m[f"DRB.UEThp{d}"], rel=1e-3)


def test_every_produced_value_has_a_rollup_rule() -> None:
    scn = load_scenario(CONFIG)
    for name in DU_COUNTERS + DU_DISTS + CU_COUNTERS + DU_VENDOR:
        assert scn.pm.locate(name)[2].aggregation is not None, name
