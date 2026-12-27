"""Control actions (P4.5): energy-saving sleep and wake, decisions, precedence, replay.

ASSUMPTIONS.md A1-A8. The run-level tests share one baseline day, one live run with scripted
requests and its replay (module fixtures), compared by a SHA-256 per ROP instead of keeping
~440k records in memory.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import defaultdict
from datetime import timedelta
from typing import Any

import numpy as np
import pytest

from data_api.app import action_record
from rapps.common.actions import episode_id, ts, uid
from sim.actions.handler import ActionHandler
from sim.actions.sources import KafkaSource, ReplaySource, ScriptedSource
from sim.actions.state import SleepState
from sim.config import parse_scenario
from sim.config.models import FAULT_TYPES, ActionsConfig
from sim.output import NullWriter, RecordValidator
from sim.pipeline import DayPipeline
from sim.run import SCHEMAS, RunRequest, run_simulation
from sim.topology import build_topology

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
SCN = parse_scenario(RAW)
TOPO = build_topology(SCN)
BY_ID = TOPO.by_id()
START = DayPipeline(SCN, TOPO).start_utc
CELL = BY_ID["gnb1001-c001"]  # n78 business cell
SLEEP_AT, WAKE_AT = 60, 300  # run minutes (01:00 and 05:00 local)


def request(cell, action_type: str, data_minute: int, **over: Any) -> dict[str, Any]:
    data_time = START + timedelta(minutes=data_minute)
    rid, ver, run = "energy-saving", "0.0.1", "act"
    rec = {
        "record_type": "control",
        "action_id": uid(rid, ver, run, cell.du_ldn, action_type, ts(data_time)),
        "action_type": action_type,
        "run_id": run,
        "rapp_id": rid,
        "rapp_version": ver,
        "producer": rid,
        "target_dn": cell.du_ldn,
        "cell_id": cell.cell_id,
        "gnb_id": cell.gnb_id,
        "episode_id": episode_id(rid, ver, run, cell.du_ldn, data_time),
        "data_time": ts(data_time),
        "published_at": ts(data_time),
        "reason": "test",
        "evidence": {},
    }
    rec.update(over)
    return rec


# --- decisions -----------------------------------------------------------------------------


def handler(**cfg: Any) -> ActionHandler:
    return ActionHandler(ActionsConfig(**cfg), TOPO, START, SCN.pm.granularity_sec)


def no_fault(_pos: int) -> frozenset[str]:
    return frozenset()


def faults(*types: str):
    return lambda _pos: frozenset(types)


def test_sleep_then_wake_is_applied() -> None:
    h = handler()
    d = h.decide(request(CELL, "cell_sleep", 59), 60, no_fault)
    assert d is not None and d.applied and d.cell_pos == CELL.pos
    assert h.state.asleep(CELL.pos)
    d = h.decide(request(CELL, "cell_wake", 99), 100, no_fault)
    assert d is not None and d.applied
    assert not h.state.asleep(CELL.pos)
    res = h.result(d)
    assert res["status"] == "applied" and res["reject_reason"] is None
    assert res["effective_rop"] == ts(START + timedelta(minutes=100))
    RecordValidator(REPO_ROOT / SCHEMAS["action"], mode="all").check_rop([res], 0)


@pytest.mark.parametrize(
    ("setup", "req", "minute", "fault", "reason"),
    [
        (
            [],
            request(CELL, "cell_sleep", 0, target_dn="ManagedElement=x"),
            1,
            None,
            "unknown_cell",
        ),
        ([], request(CELL, "cell_sleep", 0, cell_id="gnb1001-c002"), 1, None, "unknown_cell"),
        ([], request(CELL, "cell_sleep", 0), 16, None, "too_late"),
        ([("cell_sleep", 0, 1)], request(CELL, "cell_sleep", 30), 31, None, "already_asleep"),
        ([], request(CELL, "cell_wake", 0), 1, None, "not_asleep"),
        ([("cell_sleep", 0, 1)], request(CELL, "cell_wake", 10), 11, None, "rate_limited"),
        ([], request(CELL, "cell_sleep", 0), 1, {"cell_outage"}, "in_fault"),
    ],
)
def test_reject_reasons(setup, req, minute: int, fault, reason: str) -> None:
    h = handler()
    for action_type, data_minute, at in setup:
        assert h.decide(request(CELL, action_type, data_minute), at, no_fault).applied
    d = h.decide(req, minute, faults(*(fault or ())))
    assert d is not None and d.status == "rejected" and d.reject_reason == reason
    res = h.result(d)
    assert res["effective_rop"] is None
    RecordValidator(REPO_ROOT / SCHEMAS["action"], mode="all").check_rop([res], 0)


def test_an_overload_wake_is_never_rate_limited() -> None:
    """A wake for an overloaded neighbour (reason neighbour_load_high) bypasses the dwell time;
    a normal wake and a sleep do not. The result repeats the request's reason."""
    h = handler()
    other = BY_ID["gnb1001-c002"]
    assert h.decide(request(CELL, "cell_sleep", 0), 1, no_fault).applied
    d = h.decide(request(CELL, "cell_wake", 2, reason="neighbour_load_high"), 3, no_fault)
    assert d is not None and d.applied
    res = h.result(d)
    assert res["reason"] == "neighbour_load_high"
    RecordValidator(REPO_ROOT / SCHEMAS["action"], mode="all").check_rop([res], 0)
    d = h.decide(request(CELL, "cell_sleep", 4, reason="night_low_load"), 5, no_fault)
    assert d is not None and d.reject_reason == "rate_limited"
    assert h.result(d)["reason"] == "night_low_load"
    assert h.decide(request(other, "cell_sleep", 0), 1, no_fault).applied
    d = h.decide(request(other, "cell_wake", 2, reason="window_end"), 3, no_fault)
    assert d is not None and d.reject_reason == "rate_limited"
    strict = handler(overload_wake_reasons=[])  # the exemption comes from config
    assert strict.decide(request(CELL, "cell_sleep", 0), 1, no_fault).applied
    d = strict.decide(request(CELL, "cell_wake", 2, reason="neighbour_load_high"), 3, no_fault)
    assert d is not None and d.reject_reason == "rate_limited"


def test_a_wake_is_never_rejected_for_a_fault() -> None:
    h = handler()
    assert h.decide(request(CELL, "cell_sleep", 0), 1, no_fault).applied
    assert h.decide(request(CELL, "cell_wake", 30), 31, faults(*FAULT_TYPES)).applied


ALARMED = {"cell_outage", "transport_bottleneck"}


@pytest.mark.parametrize("fault_type", FAULT_TYPES)
def test_only_an_alarmed_fault_rejects_a_sleep(fault_type: str) -> None:
    """A fault without an alarm never changes a decision: the result is the one the request gets
    without any fault, so no control_result reveals it (A2)."""
    with_fault, without = handler(), handler()
    req = request(CELL, "cell_sleep", 0, reason="night_low_load")
    d = with_fault.decide(req, 1, faults(fault_type))
    ref = without.decide(dict(req), 1, no_fault)
    assert d is not None and ref is not None
    if fault_type in ALARMED:
        assert d.reject_reason == "in_fault"
    else:
        assert d.applied
        assert with_fault.result(d, "t") == without.result(ref, "t")


def test_the_alarmed_fault_types_come_from_config() -> None:
    assert set(ActionsConfig().alarmed_fault_types) == ALARMED
    assert SCN.actions.alarmed_fault_types == ["cell_outage", "transport_bottleneck"]
    strict = handler(alarmed_fault_types=list(FAULT_TYPES))
    d = strict.decide(request(CELL, "cell_sleep", 0), 1, faults("sleeping_cell"))
    assert d is not None and d.reject_reason == "in_fault"
    with pytest.raises(ValueError, match="unknown fault types"):
        ActionsConfig(alarmed_fault_types=["cell_on_fire"])


def test_a_duplicate_action_id_is_ignored() -> None:
    h = handler()
    req = request(CELL, "cell_sleep", 0)
    assert h.decide(req, 1, no_fault).applied
    assert h.decide(dict(req), 2, no_fault) is None


def test_day_mask_spans_days() -> None:
    s = SleepState(3)
    assert s.day_mask(0) is None
    s.sleep(1, 1400, "a")
    m0, m1 = s.day_mask(0), s.day_mask(1)
    assert m0 is not None and m0[1].sum() == 40 and m0[1, 1400:].all()
    assert m1 is not None and m1[1].all()  # still asleep
    s.wake(1, 1440 + 100)
    m1 = s.day_mask(1)
    assert m1 is not None and m1[1].sum() == 100 and not m1[[0, 2]].any()
    assert s.day_mask(2) is None


# --- one day with a sleep mask -------------------------------------------------------------


def mask(*spans: tuple[int, int, int]) -> np.ndarray:
    m = np.zeros((len(TOPO.cells), 1440), dtype=bool)
    for pos, lo, hi in spans:
        m[pos, lo:hi] = True
    return m


@pytest.fixture(scope="module")
def days():
    p = DayPipeline(SCN, TOPO)
    base = p.day(0)
    return base, p.day(0, mask((CELL.pos, SLEEP_AT, WAKE_AT)))


def test_a_sleeping_cell_is_available_without_prbs_or_traffic(days) -> None:
    _, es = days
    r = es.results[CELL.pos]
    asleep = slice(SLEEP_AT, WAKE_AT)
    assert r.es_sleep is not None and r.es_sleep[asleep].all()
    assert (r.cell_avail_pct == 100).all()
    assert (r.util_dl[asleep] == 0).all() and (r.active_ues[asleep] == 0).all()
    assert (r.estab_att[asleep] == 0).all()
    assert r.cu is not None and (r.cu.ho_in_intra[asleep] == 0).all()  # no handover target


def test_its_load_moves_to_same_carrier_neighbours(days) -> None:
    base, es = days
    (spill,) = es.es_spills
    assert spill.cell_pos == CELL.pos and es.spills == base.spills
    assert {TOPO.cells[j].carrier for j in spill.nbr_pos} == {CELL.carrier}
    assert set(spill.nbr_pos) == {
        BY_ID[n].pos for n in CELL.neighbours if BY_ID[n].carrier == CELL.carrier
    }
    asleep = slice(SLEEP_AT, WAKE_AT)
    off = spill.offered_dl.sum()
    assert off > 0 and abs(spill.lost_dl.sum()) < 1e-6 * off  # night: all absorbed
    for j in spill.nbr_pos:
        assert (
            es.traffic.offered_dl_mbps[j, asleep].sum()
            > base.traffic.offered_dl_mbps[j, asleep].sum()
        )


def test_the_gnb_saves_energy_while_the_cell_sleeps(days) -> None:
    base, es = days
    k = [g.gnb_id for g in SCN.gnbs].index(CELL.gnb_id)
    pm = SCN.carriers[CELL.carrier].power_model_w
    saved = base.gnbs[k].power_avg[SLEEP_AT:WAKE_AT] - es.gnbs[k].power_avg[SLEEP_AT:WAKE_AT]
    # at least idle - sleep per minute, less what the neighbours draw for the extra load
    assert saved.mean() > 0.9 * (pm.idle - pm.sleep)
    assert np.array_equal(base.gnbs[k].power_avg[:SLEEP_AT], es.gnbs[k].power_avg[:SLEEP_AT])


def test_an_outage_takes_precedence_and_the_sleep_resumes_after_it() -> None:
    raw = copy.deepcopy(RAW)
    raw["faults"]["scheduled"] = [
        {
            "fault_id": "t-out",
            "type": "cell_outage",
            "cell_id": CELL.cell_id,
            "start": (START + timedelta(minutes=100)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "duration_min": 60,
        }
    ]
    scn = parse_scenario(raw)
    p = DayPipeline(scn, build_topology(scn))
    d = p.day(0, mask((CELL.pos, SLEEP_AT, WAKE_AT)))
    r = d.results[CELL.pos]
    assert r.es_sleep is not None
    assert (r.cell_avail_pct[100:160] == 0).all() and not r.es_sleep[100:160].any()
    assert (r.cell_avail_pct[SLEEP_AT:100] == 100).all() and r.es_sleep[SLEEP_AT:100].all()
    assert (r.cell_avail_pct[160:WAKE_AT] == 100).all() and r.es_sleep[160:WAKE_AT].all()
    (out,) = [s for s in d.spills if s.fault_id == "t-out"]
    assert out.cell_pos == CELL.pos and out.offered_dl.sum() > 0  # the outage spills as usual
    assert not d.es_spills[0].offered_dl[100 - SLEEP_AT : 160 - SLEEP_AT].any()


# --- runs: live requests, the action log, replay -------------------------------------------


class HashWriter(NullWriter):
    """A SHA-256 per ROP (begin_time) of the records as published, and the records of some
    DNs."""

    def __init__(self, keep: set[str]) -> None:
        super().__init__()
        self.rop: dict[str, Any] = defaultdict(hashlib.sha256)
        self.kept: list[dict[str, Any]] = []
        self._keep = keep

    def write(self, records: list[dict[str, Any]]) -> int:
        for rec in records:
            self.rop[rec["begin_time"]].update(json.dumps(rec).encode())
            if rec["meas_obj_ldn"] in self._keep:
                self.kept.append(rec)
        return super().write(records)

    def digests(self) -> dict[str, str]:
        return {k: v.hexdigest() for k, v in self.rop.items()}


def run(source, days: int = 1, scn=SCN) -> tuple[HashWriter, list[dict[str, Any]], Any]:
    gnb = next(o.ldn for o in TOPO.gnb_objects if o.gnb_id == CELL.gnb_id)
    w = HashWriter({CELL.du_ldn, gnb, *(o.ldn for o in TOPO.gnb_objects)})
    results: list[dict[str, Any]] = []
    summary = run_simulation(
        scn,
        RunRequest("act", "backfill", days=days),
        cfg_hash="test",
        validator=RecordValidator(REPO_ROOT / SCHEMAS["pm"], mode="off"),
        writer=w,
        actions=source,
        on_results=results.extend,
    )
    return w, results, summary


def scripted() -> ScriptedSource:
    sleep = request(CELL, "cell_sleep", SLEEP_AT - 1)
    return ScriptedSource(
        {
            SLEEP_AT: [sleep],
            SLEEP_AT + 5: [dict(sleep), request(CELL, "cell_sleep", SLEEP_AT + 4)],  # dup, asleep
            WAKE_AT: [request(CELL, "cell_wake", WAKE_AT - 1)],
        }
    )


@pytest.fixture(scope="module")
def runs():
    base = run(ScriptedSource({}))
    live = run(scripted())
    replay = run(ReplaySource.from_results(live[1], "act"))
    return base, live, replay


def test_a_run_without_requests_is_unchanged(runs) -> None:
    (base, results, summary), *_ = runs
    plain = HashWriter(set())
    run_simulation(
        SCN,
        RunRequest("act", "backfill", days=1),
        cfg_hash="test",
        validator=RecordValidator(REPO_ROOT / SCHEMAS["pm"], mode="off"),
        writer=plain,
    )
    assert plain.digests() == base.digests()
    assert results == [] and summary.actions_applied == summary.actions_rejected == 0


def test_requests_apply_from_their_effective_rop(runs) -> None:
    (base, _, _), (live, results, summary), _ = runs
    assert summary.actions_applied == 2 and summary.actions_rejected == 1
    assert [(r["action_type"], r["status"], r["reject_reason"]) for r in results] == [
        ("cell_sleep", "applied", None),
        ("cell_sleep", "rejected", "already_asleep"),
        ("cell_wake", "applied", None),
    ]
    assert results[0]["effective_rop"] == ts(START + timedelta(minutes=SLEEP_AT))
    b, lv = base.digests(), live.digests()
    keys = sorted(b)
    assert [b[k] == lv[k] for k in keys[:SLEEP_AT]] == [True] * SLEEP_AT  # published before
    assert b[keys[SLEEP_AT]] != lv[keys[SLEEP_AT]]
    du = [r for r in live.kept if r["meas_obj_ldn"] == CELL.du_ldn]
    es = [r["vendor_ext"].get("VS.EsSleepTime", 0) for r in du]
    assert es == [0] * SLEEP_AT + [60] * (WAKE_AT - SLEEP_AT) + [0] * (1440 - WAKE_AT)
    asleep = du[SLEEP_AT:WAKE_AT]
    assert all(r["measurements"]["RRU.PrbAvailDl"] == 0 for r in asleep)
    assert all(r["measurements"]["RRU.PrbUsedDl"] == 0 for r in asleep)
    assert all(r["measurements"]["CellAvailNRCellDU"] == 100 for r in asleep)
    assert "VS.EsSleepTime" not in du[0]["vendor_ext"]


def test_replaying_the_action_log_is_bit_identical(runs) -> None:
    _, (live, results, _), (replay, replay_results, summary) = runs
    assert replay.digests() == live.digests()
    assert summary.actions_applied == 2 and summary.actions_rejected == 0
    strip = ("published_at", "run_id")
    applied = [
        {k: v for k, v in r.items() if k not in strip} for r in results if r["status"] == "applied"
    ]
    again = [{k: v for k, v in r.items() if k not in strip} for r in replay_results]
    assert again == applied


def test_a_replayed_request_that_is_rejected_fails_the_run() -> None:
    bad = request(CELL, "cell_wake", 9)  # never asleep: not_asleep
    log = [
        {
            **bad,
            "record_type": "control_result",
            "status": "applied",
            "producer": "sim",
            "effective_rop": ts(START + timedelta(minutes=10)),
            "reject_reason": None,
        }
    ]
    with pytest.raises(RuntimeError, match="not_asleep"):
        run_simulation(
            SCN,
            RunRequest("act", "backfill", days=1),
            cfg_hash="test",
            validator=RecordValidator(REPO_ROOT / SCHEMAS["pm"], mode="off"),
            writer=NullWriter(),
            actions=ReplaySource.from_results(log, "act"),
        )


def test_no_control_result_reveals_an_unalarmed_fault() -> None:
    """One scheduled fault of every type, each on its own n78 cell (the transport bottleneck on
    gNB 1003), and a cell_sleep for each target while its fault is active. Only the alarmed
    faults reject the sleep; the results of the others, as published and as served by the data
    API (/v1/actions), are those of a cell without a fault and name no fault."""
    n78 = lambda g: [c for c in TOPO.cells if c.gnb_id == g and c.carrier == "n78_100"]  # noqa: E731
    cells = dict(zip(FAULT_TYPES, n78(1002)[:5], strict=False))
    cells["transport_bottleneck"] = n78(1003)[0]
    at = lambda m: (START + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S+00:00")  # noqa: E731
    params = {
        "interference_spike": {"sinr_drop_db": 8},
        "gradual_degradation": {"sinr_drift_db_per_day": 1.5},
        "transport_bottleneck": {"capacity_cap_pct": 30},
    }
    scheduled = []
    for t, cell in cells.items():
        f = {
            "fault_id": "t-" + t.replace("_", "-"),
            "type": t,
            "start": at(60),
            "duration_min": 120,
        }
        f |= {"gnb_id": cell.gnb_id} if t == "transport_bottleneck" else {"cell_id": cell.cell_id}
        scheduled.append(f | params.get(t, {}))
    raw = copy.deepcopy(RAW)
    for f in raw["faults"]["random"].values():
        for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
            if k in f:
                f[k] = 0
    raw["faults"]["enabled"] = True
    raw["faults"]["scheduled"] = scheduled
    src = ScriptedSource({90: [request(c, "cell_sleep", 89) for c in cells.values()]})
    _, results, _ = run(src, scn=parse_scenario(raw))
    by_cell = {r["cell_id"]: r for r in results}
    assert len(by_cell) == len(cells)
    served = {c: action_record(r) for c, r in by_cell.items()}
    for t, cell in cells.items():
        res, out = by_cell[cell.cell_id], served[cell.cell_id]
        if t in ALARMED:
            assert res["reject_reason"] == out["reject_reason"] == "in_fault"
            continue
        assert res["status"] == out["status"] == "applied", t
        assert res["reject_reason"] is None and out["reject_reason"] is None
        text = json.dumps([res, out])
        assert not any(name in text for name in (*FAULT_TYPES, "t-", "fault")), text
    # control: with every type alarmed, every sleep is rejected, so each fault is active then
    raw["actions"]["alarmed_fault_types"] = list(FAULT_TYPES)
    src = ScriptedSource({90: [request(c, "cell_sleep", 89) for c in cells.values()]})
    _, strict, _ = run(src, scn=parse_scenario(raw))
    assert sorted(r["reject_reason"] for r in strict) == ["in_fault"] * len(cells)


@pytest.mark.slow
def test_the_next_day_is_unchanged_after_a_sleep_and_wake() -> None:
    """The engine streams are left where a day without sleep leaves them (A7)."""
    base, _, _ = run(ScriptedSource({}), days=2)
    live, _, _ = run(scripted(), days=2)
    b, lv = base.digests(), live.digests()
    day1 = sorted(b)[1440:]
    assert len(day1) == 1440 and all(b[k] == lv[k] for k in day1)


@pytest.mark.slow
def test_a_sleep_across_midnight_replays_identically() -> None:
    src = ScriptedSource(
        {
            1400: [request(CELL, "cell_sleep", 1399)],
            1440 + 120: [request(CELL, "cell_wake", 1440 + 119)],
        }
    )
    live, results, summary = run(src, days=2)
    assert summary.actions_applied == 2
    replay, _, _ = run(ReplaySource.from_results(results, "act"), days=2)
    assert replay.digests() == live.digests()
    du = [r for r in live.kept if r["meas_obj_ldn"] == CELL.du_ldn]
    es = [r["vendor_ext"].get("VS.EsSleepTime", 0) > 0 for r in du]
    assert sum(es) == 1440 + 120 - 1400 and es[1400] and es[1440 + 119] and not es[1440 + 120]


# --- the Kafka source ----------------------------------------------------------------------


class FakeConsumer:
    def subscribe(self, topics: list[str]) -> None:
        self.topics = topics

    def poll(self, _timeout: float) -> None:
        return None

    def close(self) -> None:
        pass


def test_the_kafka_source_keeps_control_requests_of_its_run_only() -> None:
    src = KafkaSource("x", "rapp.action.v1", "act", consumer=FakeConsumer())
    try:
        a, b = request(CELL, "cell_wake", 5), request(CELL, "cell_sleep", 3)
        src.offer(json.dumps(a))
        src.offer(json.dumps(b))
        src.offer(json.dumps({**a, "run_id": "other"}))
        src.offer(json.dumps({**a, "record_type": "control_result"}))
        src.offer(b"not json")
        got = src.poll(10, START)
        assert [r["action_type"] for r in got] == ["cell_sleep", "cell_wake"]  # by data_time
        assert src.poll(11, START) == []
    finally:
        src.close()


# --- the service: live requests in paced runs, a replay through the start command ----------


@pytest.mark.slow
def test_the_service_replays_an_action_log_and_reads_live_requests_only_when_paced(runs) -> None:
    from fastapi.testclient import TestClient

    from sim.api.app import create_app
    from sim.runner import InMemoryBus, Runner

    _, (live, results, _), _ = runs
    writers: list[HashWriter] = []
    asked: list[str] = []

    def make_writer() -> HashWriter:
        writers.append(HashWriter(set()))
        return writers[-1]

    def make_actions(run_id: str) -> ScriptedSource:
        asked.append(run_id)
        return ScriptedSource({})

    bus = InMemoryBus()
    runner = Runner(
        SCN,
        "test",
        bus,
        make_writer=make_writer,
        make_validator=lambda: RecordValidator(REPO_ROOT / SCHEMAS["pm"], mode="off"),
        make_actions=make_actions,
    )
    with TestClient(create_app(lambda: (runner, bus))) as client:
        body = {"run_id": "act", "mode": "backfill", "days": 1, "replay": results}
        resp = client.post("/v1/start", json=body)
        assert resp.status_code == 202 and resp.json()["accepted"]["replay"] == len(results)
        runner.wait(300)
        assert runner.status.state == "completed"
        assert writers[0].digests() == live.digests()
        assert asked == []  # a replay reads no live requests
        resp = client.post("/v1/start", json={"run_id": "b", "mode": "backfill", "days": 1})
        runner.wait(300)
        assert asked == []  # neither does a backfill
        resp = client.post("/v1/start", json={"run_id": "p", "speed": "max", "days": 1})
        runner.wait(300)
        assert asked == ["p"]  # an accelerated run does
