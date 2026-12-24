"""Kafka writer, topology records, run events and the paced run loop (no broker needed)."""

import json
import threading
from datetime import UTC, datetime

import pytest

from sim.config import config_hash, load_scenario, read_config
from sim.output import NullWriter, RecordValidator
from sim.output.base import runtime_versions
from sim.output.kafka import DeliveryError, KafkaWriter
from sim.output.redis_latest import LatestCache
from sim.output.topology import topology_records
from sim.output.validate import schema_validator
from sim.pacing import Pacer
from sim.run import RunRequest, run_simulation, schema_paths
from sim.tools.schema_registry import Manifest, Resolved, sha256
from sim.topology import build_topology

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"
SCHEMAS = schema_paths(REPO_ROOT)
MANIFEST = Manifest.load(REPO_ROOT / "schemas/registry.json")
# event: a global id above 4 bytes too
GLOBAL_IDS = {"pm": 101, "topology": 102, "run": 103, "event": 2**40 + 7, "action": 104}
RESOLVED = {
    k: Resolved(
        MANIFEST.group,
        a.artifact,
        a.version,
        GLOBAL_IDS[k],
        sha256((REPO_ROOT / "schemas" / a.file).read_text(encoding="utf-8")),
    )
    for k, a in MANIFEST.artifacts.items()
}


def validator_for(kind: str):
    schema = json.loads(SCHEMAS[kind].read_text())
    return schema_validator(schema)


class FakeProducer:
    """Records produce() calls; acknowledges (or fails) them on poll/flush like librdkafka."""

    def __init__(self, fail_topic: str | None = None, buffer_errors: int = 0) -> None:
        self.messages: list[dict] = []
        self._pending: list[tuple] = []
        self._fail_topic = fail_topic
        self._buffer_errors = buffer_errors

    def produce(self, topic, value, key, headers, on_delivery):
        if self._buffer_errors:
            self._buffer_errors -= 1
            raise BufferError("queue full")
        msg = {"topic": topic, "key": key, "value": value, "headers": dict(headers)}
        self.messages.append(msg)
        self._pending.append((on_delivery, msg))

    def poll(self, timeout=0):
        self._deliver()
        return 0

    def flush(self, timeout=None):
        self._deliver()
        return 0

    def _deliver(self):
        pending, self._pending = self._pending, []
        for cb, msg in pending:
            cb("broker down" if msg["topic"] == self._fail_topic else None, msg)

    def topic(self, name):
        return [m for m in self.messages if m["topic"] == name]


@pytest.fixture(scope="module")
def scn():
    return load_scenario(CONFIG)


def kafka_writer(scn, producer):
    return KafkaWriter("unused:9092", scn.output.kafka.topics, RESOLVED, producer=producer)


def run(scn, writer, *, rops_days=1, **kw):
    return run_simulation(
        scn,
        RunRequest(run_id=kw.pop("run_id", "t-kafka"), days=rops_days, **kw.pop("req", {})),
        cfg_hash=config_hash(read_config(CONFIG)),
        validator=RecordValidator(SCHEMAS["pm"], mode="sample"),
        writer=writer,
        **kw,
    )


@pytest.fixture(scope="module")
def one_day(scn):
    p = FakeProducer()
    summary = run(scn, kafka_writer(scn, p))
    return p, summary


def test_pm_records_keyed_by_ldn_and_exactly_the_schema_record(one_day, scn) -> None:
    p, summary = one_day
    pm = p.topic("ran.pm.v1")
    assert len(pm) == summary.rows == 306 * 1440
    v = validator_for("pm")
    for m in pm[:600] + pm[-300:]:
        rec = json.loads(m["value"])
        assert m["key"] == rec["meas_obj_ldn"].encode()
        v.validate(rec)
        assert m["headers"]["apicurio.value.artifactId"] == b"ran.pm.v1-value"
        assert len(m["headers"]["schema.sha256"]) == 64
        assert m["headers"]["apicurio.value.version"] == b"2"
        # Apicurio 3.x DefaultHeadersHandler: globalId as an 8-byte big-endian long
        assert m["headers"]["apicurio.value.globalId"] == (101).to_bytes(8, "big")
        assert m["headers"]["apicurio.value.groupId"] == b"gnb-kpi-sim"


def test_record_count_per_rop_equals_object_count(one_day) -> None:
    p, _ = one_day
    per_rop: dict[str, int] = {}
    for m in p.topic("ran.pm.v1"):
        t = json.loads(m["value"])["begin_time"]
        per_rop[t] = per_rop.get(t, 0) + 1
    assert len(per_rop) == 1440
    assert set(per_rop.values()) == {306}  # 150 x (NRCellDU + NRCellCU) + 3 x (CU-UP + PEE)


def test_topology_published_first_and_valid(one_day, scn) -> None:
    p, _ = one_day
    assert p.messages[0]["topic"] == "ran.topology.v1"
    topo = p.topic("ran.topology.v1")
    assert len(topo) == 300 + 6  # cell DU/CU objects + GNBCUUPFunction and PEE per gNB
    v = validator_for("topology")
    for m in topo:
        obj = json.loads(m["value"])
        v.validate(obj)
        assert m["key"] == obj["dn"].encode()
    du = json.loads(topo[0]["value"])
    assert du["meas_obj_class"] == "NRCellDU" and len(du["neighbour_dns"]) == len(
        du["neighbour_cell_ids"]
    )


def test_run_events_started_then_completed(one_day) -> None:
    p, summary = one_day
    events = [json.loads(m["value"]) for m in p.topic("sim.run.v1")]
    v = validator_for("run")
    for e in events:
        v.validate(e)
    assert [e["event"] for e in events] == ["run_started", "run_completed"]
    assert events[0]["runtime"] == runtime_versions()
    assert events[0]["runtime"]["numpy"].startswith("2.4.")  # pyproject: numpy>=2.4.6,<2.5
    assert "runtime" not in events[1]
    done = events[-1]
    assert done["rows"] == summary.rows and done["rops"] == 1440 and done["speed"] == "max"
    assert done["config_hash"] == summary.config_hash


@pytest.mark.slow  # a full day to a failing broker
def test_delivery_error_fails_the_run(scn) -> None:
    w = kafka_writer(scn, FakeProducer(fail_topic="ran.pm.v1"))
    with pytest.raises(DeliveryError):
        run(scn, w)


def test_full_local_queue_is_retried(scn) -> None:
    p = FakeProducer(buffer_errors=3)
    w = kafka_writer(scn, p)
    w.write([{"meas_obj_ldn": "x", "v": 1}])
    w.flush()
    assert len(p.topic("ran.pm.v1")) == 1 and w.delivered == 1


class FakePipeline:
    def __init__(self, store):
        self.store, self.ops = store, []

    def set(self, k, v, ex):
        self.ops.append((k, v, ex))

    def execute(self):
        for k, v, ex in self.ops:
            self.store[k] = (v, ex)


class FakeRedis:
    def __init__(self):
        self.store = {}

    def pipeline(self, transaction=False):
        return FakePipeline(self.store)


class FastClock:
    """Monotonic clock that jumps forward whenever someone would wait."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 30.0
        return self.t


def test_paced_run_flushes_every_rop_updates_cache_and_stops(scn) -> None:
    cache = LatestCache(FakeRedis(), scn.output.redis.latest_kpi_key, 120)
    stop = threading.Event()
    seen = []

    def progress(info):
        seen.append(info.rops)
        if info.rops == 5:
            stop.set()

    pacer = Pacer("accelerated", 1440.0, 60, monotonic=FastClock())
    w = NullWriter()
    s = run(
        scn,
        w,
        req={"mode": "accelerated", "speed": 1440.0},
        cache=cache,
        stop=stop,
        pacer=pacer,
        on_progress=progress,
    )
    assert s.status == "stopped" and s.rops == 5 and s.rows == 5 * 306
    assert [r.status for r in w.runs] == ["running", "stopped"]
    assert cache.writes == 5 * 306 and len(cache._r.store) == 306  # latest per DN
    key = "pm:latest:ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU=1"
    value, ttl = cache._r.store[key]
    assert ttl == 120 and json.loads(value)["meas_obj_ldn"] in key
    assert seen[:5] == [1, 2, 3, 4, 5]


def test_speed_change_emits_speed_changed_event_and_final_speed(scn) -> None:
    stop = threading.Event()
    pacer = Pacer("accelerated", 1440.0, 60, monotonic=FastClock())

    def progress(info):
        if info.rops == 3:
            pacer.set_speed(2880.0, info.rops)  # what the control API does
        if info.rops == 6:
            stop.set()

    p = FakeProducer()
    w = kafka_writer(scn, p)
    run(
        scn,
        w,
        req={"mode": "accelerated", "speed": 1440.0},
        stop=stop,
        pacer=pacer,
        on_progress=progress,
    )
    events = [json.loads(m["value"]) for m in p.topic("sim.run.v1")]
    v = validator_for("run")
    for e in events:
        v.validate(e)
    assert [(e["event"], e["speed"]) for e in events] == [
        ("run_started", "1440"),
        ("speed_changed", "2880"),
        ("run_stopped", "2880"),
    ]
    assert events[1]["rops"] == 3 and events[1]["status"] == "running"
    assert ["runtime" in e for e in events] == [True, False, False]


def test_realtime_starts_at_current_minute(scn) -> None:
    stop = threading.Event()
    stop.set()  # stop before the first ROP: only the start/stop events go out
    w = NullWriter()
    s = run(scn, w, rops_days=None, req={"mode": "realtime"}, stop=stop)
    start = w.runs[0].start_utc
    now = datetime.now(UTC)
    assert start.second == 0 and abs((now - start).total_seconds()) < 120
    assert s.status == "stopped" and s.rops == 0 and w.runs[0].speed == "1"


def test_topology_records_cover_all_objects(scn) -> None:
    topo = build_topology(scn)
    recs = topology_records(scn, topo, "r", "a" * 64, "2026-01-05T08:00:00.000+00:00")
    assert {r["meas_obj_class"] for r in recs} == {"NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE"}
    assert len({r["dn"] for r in recs}) == len(recs) == 306


def test_without_registry_url_records_carry_only_the_local_hash(scn, monkeypatch, caplog) -> None:
    from sim.run import make_writer

    monkeypatch.delenv("SCHEMA_REGISTRY_URL", raising=False)
    with caplog.at_level("WARNING", logger="sim"):
        w = make_writer("kafka", scn, SCHEMAS)
    try:
        warnings = [r for r in caplog.records if "SCHEMA_REGISTRY_URL is not set" in r.message]
        assert len(warnings) == 1
        for kind, headers in w._headers.items():
            assert [k for k, _ in headers] == ["schema.sha256"], kind
            assert dict(headers)["schema.sha256"] == RESOLVED[kind].sha256.encode()
    finally:
        w.close()


def test_with_registry_url_the_ids_are_resolved_strictly(scn, monkeypatch) -> None:
    import sim.run as run_mod
    from sim.tools.schema_registry import RegistryError

    monkeypatch.setenv("SCHEMA_REGISTRY_URL", "http://registry.invalid:8080")
    calls = []
    monkeypatch.setattr(run_mod, "resolve", lambda reg, m, root: calls.append(root) or RESOLVED)
    w = run_mod.make_writer("kafka", scn, SCHEMAS)
    try:
        assert calls and dict(w._headers["pm"])["apicurio.value.version"] == b"2"
    finally:
        w.close()

    def unreachable(reg, m, root):
        raise RegistryError("registry unreachable")

    monkeypatch.setattr(run_mod, "resolve", unreachable)
    with pytest.raises(RegistryError):  # strict: no silent fallback when a URL is given
        run_mod.make_writer("kafka", scn, SCHEMAS)


def test_republished_topology_has_timezone_and_needs_the_runs_config(scn) -> None:
    from sim.tools.republish_topology import records

    raw = read_config(CONFIG)
    recs = records(raw, "t-old", config_hash(raw), "2026-12-24T00:00:00.000Z")
    assert {r["timezone"] for r in recs} == {scn.run.timezone}
    check = validator_for("topology")
    for r in recs:
        check.validate(r)
    with pytest.raises(SystemExit):
        records(raw, "t-old", "0" * 64, "2026-12-24T00:00:00.000Z")
    producer = FakeProducer()
    kafka_writer(scn, producer).publish_topology(recs)
    topo = producer.topic(scn.output.kafka.topics["topology"])
    assert len(topo) == len(recs) and producer.topic(scn.output.kafka.topics["run"]) == []
    assert all(json.loads(m["value"])["published_at"] == "2026-12-24T00:00:00.000Z" for m in topo)
