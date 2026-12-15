"""GNBCUUPFunction and PEE engine output (sim/engine/gnb.py) and records."""

import dataclasses

import numpy as np
import pytest

from sim.config import load_scenario
from sim.config.models import ModelConfig, PowerModel
from sim.counters import RecordBuilder
from sim.engine.day import InvariantError
from sim.engine.gnb import cell_power_s, check_gnb, energy_kwh, gnb_minutes
from sim.pipeline import DayPipeline
from sim.topology import build_topology

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"


@pytest.fixture(scope="module")
def day():
    scn = load_scenario(CONFIG)
    topo = build_topology(scn)
    return scn, topo, DayPipeline(scn, topo).day(0)


def test_cell_power_follows_prb_use_and_sleeps_in_outage() -> None:
    pm = PowerModel(idle=300, max=1000, sleep=60)
    samples = np.array([[0.0, 0.5, 1.0], [0.2, 0.2, 0.2]])
    p = cell_power_s(samples, np.array([False, True]), pm)
    assert p.tolist() == [[300.0, 650.0, 1000.0], [60.0, 60.0, 60.0]]
    with pytest.raises(ValueError, match="sleep <= idle <= max"):
        PowerModel(idle=300, max=200, sleep=60)


def test_pee_average_is_baseband_plus_cell_power_at_mean_prb_use(day) -> None:
    """The per-second samples average to RRU.PrbDl exactly, so Avg = baseband + sum over the
    gNB's cells of idle + (max - idle) x PRB use (or sleep), to the 0.1 W rounding."""
    scn, topo, d = day
    m = scn.engine.model
    for g in d.gnbs:
        expected = np.full(1440, m.gnb_baseband_w)
        for c in topo.cells:
            if c.gnb_id != g.gnb_id:
                continue
            pm, r = scn.carriers[c.carrier].power_model_w, d.results[c.pos]
            expected += np.where(r.outage, pm.sleep, pm.idle + (pm.max - pm.idle) * r.util_dl)
        assert np.abs(g.power_avg - expected).max() <= 0.05 + 1e-6
        assert (g.power_min < g.power_avg).all() and (g.power_avg < g.power_max).all()


def test_pee_invariants_on_every_record(day) -> None:
    scn, topo, d = day
    n = 0
    for rop in RecordBuilder(scn, topo, "pee").day(d.traffic, d.results, d.gnbs):
        for rec in rop:
            if rec["meas_obj_class"] != "PEE":
                continue
            m = rec["measurements"]
            assert set(m) == {"PEE.AvgPower", "PEE.MinPower", "PEE.MaxPower", "PEE.Energy"}
            assert m["PEE.MinPower"] <= m["PEE.AvgPower"] <= m["PEE.MaxPower"]
            assert m["PEE.Energy"] == m["PEE.AvgPower"] * 60 / 3.6e6
            assert (
                "cell_id" not in rec and rec["meas_obj_ldn"] == f"ManagedElement=gnb{rec['gnb_id']}"
            )
            n += 1
    assert n == 1440 * len(scn.gnbs)


def test_cuup_delay_rises_with_queue_load_and_is_capped() -> None:
    m = ModelConfig()
    demand = np.array([0.0, 50.0, 90.0, 200.0, 10.0])
    transport = np.array([100.0, 100.0, 100.0, 100.0, 0.0])  # last: every cell out of service
    kbit = np.array([1e5, 1e5, 1e5, 1e5, 0.0])
    g = gnb_minutes(1, np.zeros((5, 60)), demand, transport, kbit, m, 60)
    assert g.rho.tolist() == [0.0, 0.5, 0.9, 2.0, 0.0]
    base = 10 * m.pdcp_delay_base_ms  # 0.1 ms
    assert g.pdcp_delay[:4].tolist() == pytest.approx(
        [base, base / 0.5, base / 0.1, base / (1 - m.queue_rho_max)], abs=0.05
    )
    assert g.pdcp_sdus.tolist() == [8929] * 4 + [0]  # 1e5 kbit / 11.2 kbit per SDU
    assert np.isnan(g.pdcp_delay[4])  # no SDUs: undefined
    assert check_gnb(g, m, 60, m.gnb_baseband_w, m.gnb_baseband_w) == []


def test_cuup_record_omits_the_delay_without_sdus(day) -> None:
    scn, topo, d = day
    g0 = d.gnbs[0]
    sdus, delay = g0.pdcp_sdus.copy(), g0.pdcp_delay.copy()
    sdus[0], delay[0] = 0, np.nan
    gnbs = [dataclasses.replace(g0, pdcp_sdus=sdus, pdcp_delay=delay), *d.gnbs[1:]]
    rops = RecordBuilder(scn, topo, "x").day(d.traffic, d.results, gnbs)
    rop0, rop1 = next(rops), next(rops)
    cuup0 = next(r for r in rop0 if r["meas_obj_class"] == "GNBCUUPFunction")
    cuup1 = next(r for r in rop1 if r["meas_obj_class"] == "GNBCUUPFunction")
    assert cuup0["measurements"] == {} and cuup0["vendor_ext"] == {"VS.PdcpSduNbrDl": 0}
    assert set(cuup1["measurements"]) == {"DRB.PdcpSduDelayDl"}


def test_gnb_invariant_violations_are_caught(day) -> None:
    scn, _, d = day
    m, g = scn.engine.model, d.gnbs[0]
    lo, hi = 0.0, 1e9
    bad = [
        ({"power_min": g.power_avg + 1}, "MinPower <= AvgPower"),
        ({"energy_kwh": g.energy_kwh * 1.001}, "PEE.Energy"),
        ({"pdcp_delay": np.where(g.pdcp_sdus > 0, np.nan, 1.0)}, "undefined exactly"),
        ({"pdcp_delay": g.pdcp_delay * 0 + 1.0}, "outside"),
    ]
    for change, msg in bad:
        problems = check_gnb(dataclasses.replace(g, **change), m, 60, lo, hi)
        assert any(msg in p for p in problems), (msg, problems)
    assert check_gnb(g, m, 60, g.power_min.max() + 1, hi)  # below the all-asleep bound
    assert energy_kwh(np.array([3600.0]), 60).tolist() == [0.06]


def test_engine_raises_on_a_broken_gnb_invariant(monkeypatch, day) -> None:
    import sim.engine.day as engine_day

    scn, topo, _ = day
    monkeypatch.setattr(engine_day, "check_gnb", lambda *a: ["PEE: broken"])
    with pytest.raises(InvariantError, match="gNB 1001: PEE: broken"):
        DayPipeline(scn, topo).day(0)


def test_data_energy_efficiency_is_in_bit_per_joule() -> None:
    """TS 28.554 6.7.1: EE_MN,DV in bit/J; volumes are Mbit (TS 28.552) and PEE.Energy kWh."""
    scn = load_scenario(CONFIG)
    kpi = next(k for k in scn.pm.derived_kpis_clickhouse if k.id == "data_energy_efficiency")
    assert kpi.unit == "bit/J" and kpi.level == "gnb"
    assert kpi.scale == pytest.approx(1e6 / 3.6e6, rel=1e-15)  # bit/Mbit over J/kWh
    assert [f.num for f in kpi.factors] == [["DRB.PdcpSduVolumeDL", "DRB.PdcpSduVolumeUL"]]
    assert [f.den for f in kpi.factors] == [["PEE.Energy"]]
