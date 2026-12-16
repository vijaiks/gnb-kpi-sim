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
    res, gnbs = Engine(scn, topo).day_with_gnbs(t)
    rops = RecordBuilder(scn, topo, "test-run").day(t, res, gnbs)
    return scn, topo, [next(rops) for _ in range(60)]


def test_two_records_per_cell_and_per_gnb_per_rop(first_hour) -> None:
    scn, topo, rops = first_hour
    n_cells, n_gnbs = len(topo.cells), len(scn.gnbs)
    assert all(len(r) == 2 * n_cells + 2 * n_gnbs for r in rops)
    classes = [rec["meas_obj_class"] for rec in rops[0]]
    assert classes[: 2 * n_cells] == ["NRCellDU", "NRCellCU"] * n_cells
    assert classes[2 * n_cells :] == ["GNBCUUPFunction", "PEE"] * n_gnbs
    ldns = [rec["meas_obj_ldn"] for rec in rops[0][2 * n_cells :]]
    assert ldns[:2] == ["ManagedElement=gnb1001,GNBCUUPFunction=1", "ManagedElement=gnb1001"]
    assert sorted(o.ldn for o in topo.objects) == sorted(rec["meas_obj_ldn"] for rec in rops[0])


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
                assert 0 <= m["RRU.PrbDl"] <= 100 and 0 <= m["RRU.PrbUl"] <= 100
                expected = 100 * m["RRU.PrbUsedDl"] / m["RRU.PrbAvailDl"]
                assert m["RRU.PrbDl"] == pytest.approx(expected, abs=0.01)
                assert m["TB.ResidualErrNbrDl"] <= m["TB.ErrTotNbrDl"] <= m["TB.TotNbrDl"]
                assert min(m["CARR.WBCQIDist"]) >= 0
                assert m["DRB.MeanActiveUeDl"] >= 0
            elif rec["meas_obj_class"] == "NRCellCU":
                assert m["RRC.ConnEstabSucc"] <= m["RRC.ConnEstabAtt"]
                assert m["RRC.ConnMax"] >= m["RRC.ConnMean"]
            elif rec["meas_obj_class"] == "PEE":
                assert m["PEE.MinPower"] <= m["PEE.AvgPower"] <= m["PEE.MaxPower"]
                assert m["PEE.Energy"] == m["PEE.AvgPower"] * rec["granularity_sec"] / 3.6e6
            else:
                assert rec["meas_obj_class"] == "GNBCUUPFunction"
                assert rec["vendor_ext"]["VS.PdcpSduNbrDl"] > 0
                assert m["DRB.PdcpSduDelayDl"] >= 10.0  # >= base 1 ms, in 0.1 ms


def test_rrc_connections_per_active_ue_in_model_range(first_hour) -> None:
    # Night (first hour = local 00:00-01:00): ratio between base and base x (1 + boost), +- noise
    scn, _, rops = first_hour
    boost = scn.engine.model.rrc_conn_night_boost
    for rop in rops:
        cells = [r for r in rop if "cell_id" in r]
        for du, cu in zip(cells[::2], cells[1::2], strict=True):
            assert du["cell_id"] == cu["cell_id"]
            base = scn.personas[du["persona"]].rrc_conn_per_active_ue
            ratio = cu["measurements"]["RRC.ConnMean"] / du["measurements"]["DRB.MeanActiveUeDl"]
            assert 0.8 * base < ratio < 1.25 * base * (1 + boost)


def test_prb_avail_from_carrier(first_hour) -> None:
    scn, topo, rops = first_hour
    for c, du in zip(topo.cells, rops[0][: 2 * len(topo.cells) : 2], strict=True):
        assert du["measurements"]["RRU.PrbAvailDl"] == scn.carriers[c.carrier].max_prb


def test_names_and_units_checked_against_config() -> None:
    raw = json.loads(CONFIG.read_text())
    bad = copy.deepcopy(raw)
    bad["pm"]["phase_v1_ran"]["NRCellDU"] = [
        m for m in bad["pm"]["phase_v1_ran"]["NRCellDU"] if m["name"] != "RRU.PrbDl"
    ]
    with pytest.raises(KeyError, match="RRU.PrbDl"):
        check_names_against_config(parse_scenario(bad))
    bad = copy.deepcopy(raw)
    bad["pm"]["phase_v1_ran"]["NRCellDU"][0]["unit"] = "PRBs (max)"
    with pytest.raises(ValueError, match="unit"):
        check_names_against_config(parse_scenario(bad))


def test_throughput_equals_volume_over_time(first_hour) -> None:
    # DRB.UEThpDl = ThpVolDl / ThpTimeDl (TS 28.552 5.1.1.3.1), so rollups can use sum/sum
    _, _, rops = first_hour
    for rop in rops[::10]:
        for du in (r for r in rop if r["meas_obj_class"] == "NRCellDU"):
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


# --- Phase 3 DU counters ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def busy_hour():
    """10:00-11:00 local on a weekday (business busy hour), all cells, no faults."""
    from sim.pipeline import DayPipeline

    raw = json.loads(CONFIG.read_text())
    raw["faults"]["enabled"] = False
    scn = parse_scenario(raw)
    topo = build_topology(scn)
    d = DayPipeline(scn, topo).day(0)
    rops = list(RecordBuilder(scn, topo, "p3").day(d.traffic, d.results, d.gnbs))[600:660]
    return scn, [r for rop in rops for r in rop if r["meas_obj_class"] == "NRCellDU"]


def test_phase3_du_counter_invariants(busy_hour) -> None:
    scn, recs = busy_hour
    bins = {n: scn.pm.measurement("NRCellDU", n).bin_count for n in DU_DISTS}
    for rec in recs:
        m = rec["measurements"]
        assert {k: len(m[k]) for k in DU_DISTS} == bins
        assert m["TB.ResidualErrNbrUl"] <= m["TB.ErrTotNbrUl"] <= m["TB.TotNbrUl"]
        assert sum(m["CARR.PDSCHMCSDist"]) == m["TB.TotNbrDl"]
        assert sum(m["CARR.PUSCHMCSDist"]) == m["TB.TotNbrUl"]
        assert m["DRB.MaxActiveUeDl"] >= m["DRB.MeanActiveUeDl"]
        assert m["DRB.MaxActiveUeUl"] >= m["DRB.MeanActiveUeUl"]
        assert m["DRB.RlcSduDelayDl"] >= 0 and m["DRB.AirIfDelayDl"] >= 0
        assert min(m["RACH.PreambleACell"], m["RACH.PreambleBCell"]) >= 0
        assert m["CellAvailNRCellDU"] == 100
        # 60 one-second samples; their mean is RRU.PrbDl (exact before binning, ASSUMPTIONS
        # C15), so the bin-midpoint mean is within half a bin (5 points) of it
        dist = m["RRU.PrbTotDlDist"]
        assert sum(dist) == 60
        midpoint_mean = sum(c * (10 * k + 5) for k, c in enumerate(dist)) / 60
        assert abs(midpoint_mean - m["RRU.PrbDl"]) <= 5.0 + 1e-9


def test_delay_and_mcs_follow_load_and_sinr(busy_hour) -> None:
    _, recs = busy_hour
    prb = [r["measurements"]["RRU.PrbDl"] for r in recs]
    rlc = [r["measurements"]["DRB.RlcSduDelayDl"] for r in recs]
    assert max(rlc) <= 10 * 2.0 / (1 - 0.95) + 0.05  # rho limited to queue_rho_max
    hi = [d for p, d in zip(prb, rlc, strict=True) if p > 60]
    lo = [d for p, d in zip(prb, rlc, strict=True) if p < 30]
    assert hi and lo and min(hi) > max(lo)  # queueing delay grows with load

    def mean_mcs(r):
        d = r["measurements"]["CARR.PDSCHMCSDist"]
        return sum(k * c for k, c in enumerate(d)) / max(sum(d), 1)

    by_sinr = sorted((r["vendor_ext"]["VS.SinrAvgDb"], mean_mcs(r)) for r in recs)
    low, high = by_sinr[: len(by_sinr) // 4], by_sinr[-len(by_sinr) // 4 :]
    assert sum(x for _, x in high) / len(high) > sum(x for _, x in low) / len(low) + 5


def test_engine_mcs_table_matches_config() -> None:
    from sim.config.models import MCS_TABLES
    from sim.engine.radio import MCS_TABLES_QM_R

    for mod, (_, n) in MCS_TABLES.items():
        assert len(MCS_TABLES_QM_R[mod]) == n
