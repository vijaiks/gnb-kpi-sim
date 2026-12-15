"""Fault timeline (sim/faults): rates, determinism, overlap rule, day-by-day = single pass,
labels <-> effects one-to-one, label schema."""

import copy
import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from jsonschema import Draft202012Validator

from sim.config import parse_scenario
from sim.faults import FaultSchedule, day_effects, fault_label, target_dns
from sim.faults.model import CELL_FAULT_TYPES, cuup_dn
from sim.faults.schedule import MINUTES_PER_DAY
from sim.timeutil import local_start_to_utc
from sim.topology import build_topology

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
EVENT_SCHEMA = json.loads((REPO_ROOT / "schemas/event-record.schema.json").read_text())


def scenario(mutate=None):
    raw = copy.deepcopy(RAW)
    if mutate:
        mutate(raw)
    return parse_scenario(raw)


def schedule(scn) -> FaultSchedule:
    topo = build_topology(scn)
    return FaultSchedule(scn, topo, local_start_to_utc(scn.run.start_time, scn.run.timezone))


def key(f) -> tuple:
    return (f.fault_id, f.type, f.gnb_id, f.cells, f.start_min, f.end_min, f.params, f.source)


# --- rates ---------------------------------------------------------------------------------


def test_random_fault_counts_match_configured_rates() -> None:
    """~10,000 cell-days: candidates per type ~ Poisson(rate x targets x days), within 3 sigma."""
    days = 67  # 150 cells x 67 days = 10,050 cell-days

    def boost(d):  # enough gNB-days for a meaningful transport count (3 gNBs x 67 days)
        d["faults"]["random"]["transport_bottleneck"]["rate_per_gnb_per_day"] = 0.5

    scn = scenario(boost)
    fs = schedule(scn)
    fs.ensure(days - 1)
    rnd = scn.faults.random
    candidates = Counter(f.type for f in fs.accepted + fs.dropped if f.source == "random")
    n_cells = len(build_topology(scn).cells)
    expected = {t: getattr(rnd, t).rate_per_cell_per_day * n_cells * days for t in CELL_FAULT_TYPES}
    expected["transport_bottleneck"] = 0.5 * len(scn.gnbs) * days
    for ftype, lam in expected.items():
        assert abs(candidates[ftype] - lam) <= 3 * np.sqrt(lam), (ftype, candidates[ftype], lam)
    # the overlap rule drops only a small share
    assert len(fs.dropped) <= 0.1 * (len(fs.accepted) + len(fs.dropped))


def test_durations_and_params_within_config_ranges() -> None:
    scn = scenario()
    fs = schedule(scn)
    fs.ensure(89)
    rnd = scn.faults.random
    for f in fs.accepted:
        if f.source != "random":
            continue
        cfg = getattr(rnd, f.type)
        assert cfg.duration_min[0] <= f.end_min - f.start_min <= cfg.duration_min[1]
        if f.type == "interference_spike":
            assert cfg.sinr_drop_db[0] <= f.param("sinr_drop_db") <= cfg.sinr_drop_db[1]
        if f.type == "transport_bottleneck":
            lo, hi = cfg.capacity_cap_pct
            assert lo <= f.param("capacity_cap_pct") <= hi
            assert len(f.cells) == 50
        else:
            assert len(f.cells) == 1


# --- scheduled faults and determinism -------------------------------------------------------


def test_scheduled_faults_are_placed_in_run_local_time() -> None:
    scn = scenario()
    fs = schedule(scn)
    by_id = {f.fault_id: f for f in fs.faults_between(0, 30 * MINUTES_PER_DAY)}
    f1, f2 = by_id["f-001"], by_id["f-002"]
    # run starts 2026-01-05 00:00 PST; f-001 2026-01-15 02:00 PST = day 10 + 120 min
    assert (f1.start_min, f1.end_min) == (10 * 1440 + 120, 10 * 1440 + 210)
    assert f1.type == "cell_outage" and f1.cells == ("gnb1002-c017",)
    assert (f2.start_min, f2.end_min) == (17 * 1440 + 480, 17 * 1440 + 540)
    assert f2.type == "transport_bottleneck" and f2.param("capacity_cap_pct") == 40
    assert len(f2.cells) == 50 and all(c.startswith("gnb1001-") for c in f2.cells)


def test_same_seed_same_faults_different_seed_different() -> None:
    a, b = schedule(scenario()), schedule(scenario())
    c = schedule(scenario(lambda d: d["run"].__setitem__("seed", 43)))
    fa, fb, fc = (s.faults_between(0, 30 * MINUTES_PER_DAY) for s in (a, b, c))
    assert [key(f) for f in fa] == [key(f) for f in fb]
    random_a = {key(f) for f in fa if f.source == "random"}
    random_c = {key(f) for f in fc if f.source == "random"}
    assert random_a and random_c and random_a.isdisjoint(random_c)
    # scheduled faults do not depend on the seed
    assert {key(f) for f in fa if f.source == "scheduled"} == {
        key(f) for f in fc if f.source == "scheduled"
    }


def test_disabled_faults_produce_nothing() -> None:
    fs = schedule(scenario(lambda d: d["faults"].__setitem__("enabled", False)))
    assert fs.faults_between(0, 30 * MINUTES_PER_DAY) == []


# --- overlap rule ---------------------------------------------------------------------------


def test_one_fault_per_cell_at_a_time() -> None:
    def busy(d):  # high rates so overlaps actually happen
        for t in CELL_FAULT_TYPES:
            d["faults"]["random"][t]["rate_per_cell_per_day"] = 0.3
        d["faults"]["random"]["transport_bottleneck"]["rate_per_gnb_per_day"] = 0.5

    fs = schedule(scenario(busy))
    fs.ensure(29)
    assert fs.dropped, "the test needs some overlapping candidates"
    acc = fs.accepted
    for i, a in enumerate(acc):
        for b in acc[i + 1 :]:
            assert not a.overlaps(b), (a.fault_id, b.fault_id)
    # every dropped candidate collided with an accepted or scheduled fault
    for d in fs.dropped:
        assert any(d.overlaps(a) for a in acc), d.fault_id


def test_scheduled_fault_wins_over_earlier_random_fault() -> None:
    """A random fault drawn before the scheduled one (earlier day) is dropped if it would run
    into the scheduled fault: scheduled faults always win."""

    def busy(d):
        d["faults"]["random"]["gradual_degradation"]["rate_per_cell_per_day"] = 1.0
        d["faults"]["random"]["gradual_degradation"]["duration_min"] = [4000, 4320]

    fs = schedule(scenario(busy))
    f001 = next(f for f in fs.scheduled if f.fault_id == "f-001")
    fs.ensure(12)
    collided = [d for d in fs.dropped if d.overlaps(f001)]
    assert collided and all(d.start_min < f001.start_min for d in collided)
    assert f001 in fs.accepted
    assert not any(a.overlaps(f001) for a in fs.accepted if a is not f001)


# --- realtime (day by day) == backfill (one pass), across midnight --------------------------


def test_day_by_day_equals_single_pass_across_midnight() -> None:
    def crossing(d):
        d["run"]["start_time"] = "2026-01-15T00:00:00"
        d["faults"]["scheduled"].append(
            {
                "fault_id": "f-mid",
                "type": "interference_spike",
                "cell_id": "gnb1003-c005",
                "start": "2026-01-15T23:00:00",
                "duration_min": 120,
                "sinr_drop_db": 7,
            }
        )
        d["faults"]["random"]["interference_spike"]["rate_per_cell_per_day"] = 0.2

    scn = scenario(crossing)
    realtime, backfill = schedule(scn), schedule(scn)
    per_day = [realtime.day(d) for d in range(3)]  # open-ended, one day at a time
    whole = backfill.faults_between(0, 3 * MINUTES_PER_DAY)  # 3 days known up front
    merged = {key(f) for day in per_day for f in day}
    assert merged == {key(f) for f in whole}
    crossers = [f for f in whole if f.start_min // 1440 != (f.end_min - 1) // 1440]
    assert any(f.fault_id == "f-mid" for f in crossers)
    assert any(f.source == "random" for f in crossers)
    for d in range(3):
        a, b = (
            day_effects(realtime, build_topology(scn), d),
            day_effects(backfill, build_topology(scn), d),
        )
        assert np.array_equal(a.sinr_drop_db, b.sinr_drop_db)
        assert [f.fault_id for f in a.faults] == [f.fault_id for f in b.faults]
    # a fault crossing midnight is in both days, with its effect split at the boundary
    mid = next(f for f in whole if f.fault_id == "f-mid")
    topo = build_topology(scn)
    pos = topo.by_id()["gnb1003-c005"].pos
    d0, d1 = day_effects(backfill, topo, 0), day_effects(backfill, topo, 1)
    assert mid.fault_id in {f.fault_id for f in d0.faults} & {f.fault_id for f in d1.faults}
    assert (d0.sinr_drop_db[pos, 1380:] == 7).all() and (d1.sinr_drop_db[pos, :60] == 7).all()
    assert d1.sinr_drop_db[pos, 60] == 0


# --- labels <-> effects ---------------------------------------------------------------------


def test_effects_exist_exactly_where_faults_are_active() -> None:
    def busy(d):
        for t in CELL_FAULT_TYPES:
            d["faults"]["random"][t]["rate_per_cell_per_day"] = 0.05
        d["faults"]["random"]["transport_bottleneck"]["rate_per_gnb_per_day"] = 0.3

    scn = scenario(busy)
    topo = build_topology(scn)
    fs = schedule(scn)
    for day in range(20):
        eff = day_effects(fs, topo, day)
        base = day * MINUTES_PER_DAY
        expect = {
            "cell_outage": np.zeros_like(eff.outage),
            "sleeping_cell": np.zeros_like(eff.outage),
            "interference_spike": np.zeros_like(eff.outage),
            "gradual_degradation": np.zeros_like(eff.outage),
            "transport_bottleneck": np.zeros_like(eff.outage),
        }
        pos = topo.by_id()
        for f in eff.faults:
            for cid in f.cells:
                for t in range(MINUTES_PER_DAY):
                    if f.active(base + t):
                        expect[f.type][pos[cid].pos, t] = True
            # the label lists exactly the direct targets: cells (DU, CU), CU-UP for transport
            cell_dns = tuple(dn for cid in f.cells for dn in (pos[cid].du_ldn, pos[cid].cu_ldn))
            gnb = (cuup_dn(topo, f.gnb_id),) if f.type == "transport_bottleneck" else ()
            assert target_dns(f, topo) == gnb + cell_dns
        drop_types = expect["interference_spike"] | expect["gradual_degradation"]
        assert np.array_equal(eff.outage, expect["cell_outage"])
        assert np.array_equal(eff.sleeping, expect["sleeping_cell"])
        assert np.array_equal(eff.sinr_drop_db > 0, drop_types)  # no effect without label
        assert np.array_equal(eff.capacity_cap < 1, expect["transport_bottleneck"])
        # gNB records: only transport faults, on the CU-UP record
        for g, spans in eff.gnb_spans.items():
            ids = {sp.fault_id for sp in spans}
            assert ids == {
                f.fault_id for f in eff.faults if f.gnb_id == g and f.type == "transport_bottleneck"
            }
        # active ids per cell and minute == the faults whose effect is applied there
        for c in topo.cells:
            for t in (0, 359, 720, 1439):
                ids = set(eff.ids_at(eff.cell_spans[c.pos], t))
                applied = {
                    f.fault_id for f in eff.faults if c.cell_id in f.cells and f.active(base + t)
                }
                assert ids == applied
                assert len(ids) <= 1  # one fault per cell


def test_gradual_degradation_drifts_and_is_capped() -> None:
    def one(d):
        d["faults"]["scheduled"] = [
            {
                "fault_id": "f-deg",
                "type": "gradual_degradation",
                "cell_id": "gnb1001-c003",
                "start": "2026-01-05T06:00:00",
                "duration_min": 9 * 1440,
                "sinr_drift_db_per_day": 1.5,
            }
        ]
        d["faults"]["random"]["gradual_degradation"]["rate_per_cell_per_day"] = 0

    scn = scenario(one)
    topo = build_topology(scn)
    fs = schedule(scn)
    pos = topo.by_id()["gnb1001-c003"].pos
    drop = np.concatenate([day_effects(fs, topo, d).sinr_drop_db[pos] for d in range(11)])
    start = 360
    assert drop[start - 1] == 0 and drop[start] > 0
    assert drop[start + 1440 - 1] == pytest.approx(1.5)  # one day in: 1.5 dB
    assert np.all(np.diff(drop[start : start + 6 * 1440]) >= 0)  # monotone drift
    assert drop.max() == 9.0  # capped at sinr_drift_max_db (reached after 6 days)
    end = start + 9 * 1440
    assert drop[end - 1] == 9.0 and drop[end] == 0  # recovers at the fault end


# --- labels ---------------------------------------------------------------------------------


def test_labels_validate_and_carry_the_applied_values() -> None:
    scn = scenario()
    topo = build_topology(scn)
    start = local_start_to_utc(scn.run.start_time, scn.run.timezone)
    fs = FaultSchedule(scn, topo, start)
    v = Draft202012Validator(EVENT_SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER)
    Draft202012Validator.check_schema(EVENT_SCHEMA)
    now = datetime(2026, 4, 1, tzinfo=UTC)
    faults = fs.faults_between(0, 30 * MINUTES_PER_DAY)
    assert {f.type for f in faults} == {
        "cell_outage", "sleeping_cell", "interference_spike", "transport_bottleneck",
        "gradual_degradation",
    }  # fmt: skip
    for f in faults:
        for phase in ("start", "end"):
            lab = fault_label(
                f, phase, run_id="r1", topo=topo, run_start_utc=start, published_at=now
            )
            v.validate(lab)
            assert lab["start"] == (start + timedelta(minutes=f.start_min)).isoformat()
            assert lab["end"] == (start + timedelta(minutes=f.end_min)).isoformat()
            assert lab["params"] == dict(f.params)
            assert lab["target_dns"] == list(target_dns(f, topo))
    f001 = next(f for f in faults if f.fault_id == "f-001")
    lab = fault_label(f001, "start", run_id="r1", topo=topo, run_start_utc=start, published_at=now)
    assert lab["start"] == "2026-01-15T10:00:00+00:00" and lab["end"] == "2026-01-15T11:30:00+00:00"
    assert lab["target_dns"] == [
        "ManagedElement=gnb1002,GNBDUFunction=1,NRCellDU=17",
        "ManagedElement=gnb1002,GNBCUCPFunction=1,NRCellCU=17",
    ]
    f002 = next(f for f in faults if f.fault_id == "f-002")
    lab = fault_label(f002, "start", run_id="r1", topo=topo, run_start_utc=start, published_at=now)
    assert lab["target_dns"][0] == "ManagedElement=gnb1001,GNBCUUPFunction=1"
    assert len(lab["target_dns"]) == 1 + 2 * 50
    assert not any(dn == "ManagedElement=gnb1001" for dn in lab["target_dns"])  # never PEE
    bad = dict(lab, scenario={"event_id": "x", "kind": "crowd", "parent_fault_id": None})
    assert not v.is_valid(bad)  # a fault label never carries a scenario block
