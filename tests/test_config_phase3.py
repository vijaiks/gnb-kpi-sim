"""Config schema 2.3: rollup rules for every counter, MCS tables, KPI factors, faults, events."""

import copy
import json
from datetime import UTC as PY_UTC
from datetime import datetime

import pytest

from sim.config import ConfigError, load_scenario, parse_scenario
from sim.config.models import ScheduledTransport
from sim.timeutil import local_to_utc_strict
from sim.topology import build_topology

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"
RAW = json.loads(CONFIG.read_text())


def counter(d: dict, cls: str, name: str) -> dict:
    return next(m for m in d["pm"]["phase_v1_ran"][cls] if m["name"] == name)


def kpi(d: dict, kpi_id: str) -> dict:
    return next(k for k in d["pm"]["derived_kpis_clickhouse"] if k["id"] == kpi_id)


def sched(d: dict, fault_id: str) -> dict:
    return next(f for f in d["faults"]["scheduled"] if f["fault_id"] == fault_id)


def event(d: dict, event_id: str) -> dict:
    return next(e for e in d["events"] if e["event_id"] == event_id)


def test_every_counter_has_a_rollup_rule() -> None:
    s = load_scenario(CONFIG)
    assert s.schema_version == "2.3"
    rules = {m.name: m.aggregation for ms in s.pm.phase_v1_ran.values() for m in ms}
    assert None not in rules.values()
    assert rules["DRB.RlcSduDelayDl"] == "weighted_avg"
    assert rules["CellAvailNRCellDU"] == "avg"
    assert (rules["PEE.MinPower"], rules["PEE.MaxPower"], rules["PEE.Energy"]) == (
        "min",
        "max",
        "sum",
    )


def test_q_decisions_are_applied() -> None:
    s = load_scenario(CONFIG)
    names = {c: {m.name for m in ms} for c, ms in s.pm.phase_v1_ran.items()}
    assert "CellAvailNRCellDU" in names["NRCellDU"]
    assert "CellUnavailableTime" not in names["NRCellDU"]
    assert {"TB.ErrTotNbrDl", "TB.ErrTotNbrUl"} <= names["NRCellDU"]
    assert not any("ErrTotal" in n for ns in names.values() for n in ns)
    assert {"DRB.PdcpSduVolumeDL", "DRB.PdcpSduVolumeUL"} <= names["NRCellCU"]
    assert names["GNBCUUPFunction"] == {"DRB.PdcpSduDelayDl"}
    mcs = s.pm.measurement("NRCellDU", "CARR.PDSCHMCSDist")
    assert (mcs.mcs_table, mcs.bin_count) == ("TS 38.214 Table 5.1.3.1-2", 28)
    assert s.pm.measurement("NRCellDU", "CARR.WBCQIDist").bin_count == 16
    assert s.pm.measurement("NRCellDU", "RRU.PrbTotDlDist").bin_count == 10


def test_cell_ids_match_topology() -> None:
    s = load_scenario(CONFIG)
    assert s.cell_gnb() == {c.cell_id: c.gnb_id for c in build_topology(s).cells}


def test_mcs_table_follows_the_se_model_modulation() -> None:
    bad = copy.deepcopy(RAW)
    bad["carriers"]["n28_20"]["max_mod_dl"] = "64QAM"  # 64QAM -> Table 5.1.3.1-1, 29 bins
    with pytest.raises(ConfigError, match="5.1.3.1-1 with 29 bins"):
        parse_scenario(bad)
    for name in ("CARR.PDSCHMCSDist", "CARR.PUSCHMCSDist"):
        counter(bad, "NRCellDU", name).update(mcs_table="TS 38.214 Table 5.1.3.1-1", bin_count=29)
    for c in bad["carriers"].values():
        c["max_mod_dl"] = "64QAM"
    assert parse_scenario(bad).pm.measurement("NRCellDU", "CARR.PUSCHMCSDist").bin_count == 29


def _drop(key):
    return lambda m: m.pop(key)


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        # rollup rules
        (lambda d: counter(d, "NRCellCU", "DRB.EstabAtt").pop("aggregation"), "no 'aggregation'"),
        (lambda d: counter(d, "NRCellDU", "DRB.AirIfDelayDl").pop("weight"), "'weight' is req"),
        (lambda d: counter(d, "NRCellDU", "TB.TotNbrDl").__setitem__("weight", "TB.TotNbrUl"),
         "'weight' is required exactly"),
        (lambda d: counter(d, "NRCellDU", "DRB.AirIfDelayDl").__setitem__("weight", "RRC.ConnMean"),
         "must be a scalar counter of NRCellDU"),
        (lambda d: counter(d, "NRCellDU", "DRB.RlcSduDelayDl").update(weight="CARR.WBCQIDist"),
         "must be a scalar counter"),
        (lambda d: counter(d, "NRCellDU", "DRB.AirIfDelayDl").__setitem__("weight", "X.Nope"),
         "X.Nope"),
        (lambda d: counter(d, "NRCellDU", "CARR.WBCQIDist").pop("bin_count"), "bin_count"),
        (lambda d: counter(d, "NRCellDU", "CARR.PDSCHMCSDist").__setitem__("mcs_table", "T 1"),
         "unknown mcs_table"),
        # KPI factors and levels
        (lambda d: kpi(d, "cell_availability")["factors"][0].__setitem__("den", ["TB.TotNbrDl"]),
         "exactly one of 'den' and 'per_rop"),
        (lambda d: kpi(d, "dl_residual_bler")["factors"][0].pop("den"), "exactly one of 'den'"),
        (lambda d: kpi(d, "data_energy_efficiency").__setitem__("level", "cell"),
         "cell-level KPI data_energy_efficiency uses PEE.Energy"),
        (lambda d: kpi(d, "integrated_dl_delay").__setitem__("level", "cell"),
         "cell-level KPI integrated_dl_delay uses DRB.PdcpSduDelayDl"),
        (lambda d: kpi(d, "dl_delay_du").__setitem__("factors", [{"num": ["TB.TotNbrDl"],
         "per_rop": True}]), "at most one of factors, terms, bin_share"),
        (lambda d: kpi(d, "dl_delay_du")["terms"][0].__setitem__("weight", "RRC.ConnMean"),
         "DRB.RlcSduDelayDl must be a mean of NRCellCU"),
        (lambda d: kpi(d, "dl_delay_du")["terms"][0].__setitem__("weight", "RRU.PrbDl"),
         "weight RRU.PrbDl must be a scalar counter"),
        (lambda d: kpi(d, "high_load_ratio")["bin_share"].__setitem__("num_min_pct", 85),
         "85.0 % is not a bin edge of RRU.PrbTotDlDist"),
        (lambda d: kpi(d, "high_load_ratio")["bin_share"].__setitem__("dist", "TB.TotNbrDl"),
         "TB.TotNbrDl is not a distribution"),
        (lambda d: kpi(d, "high_load_ratio")["bin_share"].__setitem__("den_min_pct", 90),
         "den_min_pct must be <= num_min_pct"),
        # faults
        (lambda d: sched(d, "f-001").__setitem__("cell_id", "gnb1002-c099"), "unknown cell_id"),
        (lambda d: sched(d, "f-002").__setitem__("gnb_id", 1009), "unknown gnb_id 1009"),
        (lambda d: sched(d, "f-001").__setitem__("fault_id", "fr-001"), "reserved"),
        (lambda d: sched(d, "f-002").__setitem__("fault_id", "f-001"), "duplicate"),
        (lambda d: sched(d, "f-001").__setitem__("type", "power_cut"), "power_cut"),
        (lambda d: sched(d, "f-002").__setitem__("capacity_cap_pct", 120), "capacity_cap_pct"),
        (lambda d: sched(d, "f-002").pop("capacity_cap_pct"), "capacity_cap_pct"),
        (lambda d: sched(d, "f-001").__setitem__("start", "2026-03-08T02:30:00"), "nonexistent"),
        (lambda d: sched(d, "f-001").__setitem__("start", "2026-11-01T01:30:00"), "ambiguous"),
        (lambda d: d["faults"]["scheduled"].append(
            {"fault_id": "f-003", "type": "interference_spike", "cell_id": "gnb1001-c005",
             "start": "2026-01-22T08:30:00", "duration_min": 10, "sinr_drop_db": 6}),
         "f-002 and f-003 overlap"),
        (lambda d: d["faults"]["random"]["cell_outage"].__setitem__("duration_min", [180, 10]),
         "must be ordered"),
        (lambda d: d["faults"]["random"]["interference_spike"].__setitem__("sinr_drop_db", [-1, 4]),
         "must be ordered"),
        (lambda d: d["faults"]["random"]["gradual_degradation"].__setitem__("sinr_drift_max_db", 0),
         "sinr_drift_max_db"),
        (lambda d: d["faults"].__setitem__("labels", True), "labels"),
        # events
        (lambda d: event(d, "stadium-match")["target"].__setitem__("group_id", "dt-arena"),
         "unknown group_id 'dt-arena'"),
        (lambda d: event(d, "stadium-match").__setitem__("ramp_minutes", 121), "ramp_minutes"),
        (lambda d: event(d, "stadium-match")["recurrence"].__setitem__("end", "17:00"),
         "end must be after start"),
        (lambda d: event(d, "stadium-match")["recurrence"].__setitem__("start", "25:00"), "HH:MM"),
        (lambda d: event(d, "stadium-match")["recurrence"].__setitem__("weekday", "SAT2"),
         "recurrence.weekday"),
        (lambda d: d["events"].append({**event(d, "neighbour-spillover"), "event_id": "spill-2"}),
         "at most one spillover"),
        (lambda d: event(d, "neighbour-spillover").__setitem__("absorb_share", 1.5),
         "absorb_share"),
    ],
)  # fmt: skip
def test_invalid_phase3_configs_fail_fast(mutate, fragment: str) -> None:
    bad = copy.deepcopy(RAW)
    mutate(bad)
    with pytest.raises(ConfigError, match="invalid scenario config") as exc:
        parse_scenario(bad)
    assert fragment in str(exc.value)


def test_scheduled_start_is_run_local_time_or_explicit_offset() -> None:
    s = load_scenario(CONFIG)
    f001, f002 = s.faults.scheduled
    assert f001.start_utc(s.run.timezone) == datetime(2026, 1, 15, 10, 0, tzinfo=PY_UTC)  # PST
    assert isinstance(f002, ScheduledTransport) and f002.capacity_cap_pct == 40
    raw = copy.deepcopy(RAW)
    sched(raw, "f-001")["start"] = "2026-03-08T02:30:00-08:00"  # in the DST gap, but explicit
    f = parse_scenario(raw).faults.scheduled[0]
    assert f.start_utc("America/Los_Angeles") == datetime(2026, 3, 8, 10, 30, tzinfo=PY_UTC)


def test_strict_local_time_after_transitions() -> None:
    zone = "America/Los_Angeles"
    assert local_to_utc_strict(datetime(2026, 3, 8, 3, 0), zone).hour == 10  # PDT, UTC-7
    assert local_to_utc_strict(datetime(2026, 11, 1, 2, 0), zone).hour == 10  # PST, UTC-8


def test_events_are_typed() -> None:
    s = load_scenario(CONFIG)
    match = next(e for e in s.events if e.event_id == "stadium-match")
    assert (match.recurrence.start_minute, match.recurrence.end_minute) == (18 * 60, 22 * 60)
    assert match.load_multiplier == 6.0 and match.ramp_minutes == 45
    assert s.spillover_share == 0.7
    raw = copy.deepcopy(RAW)
    raw["events"] = []
    assert parse_scenario(raw).spillover_share == 0.0
