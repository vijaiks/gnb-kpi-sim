"""Runs left running by a dead simulator process are marked interrupted on startup
(sim/output/recovery.py); no broker needed."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from sim.output.base import RunInfo
from sim.output.kafka import ORIGIN_HEADER, KafkaWriter, producer_config
from sim.output.recovery import (
    SERVICE_ORIGIN,
    interrupted_event,
    mark_interrupted,
    read_run_events,
    unfinished_runs,
)

from .test_kafka_output import RESOLVED, FakeProducer, scn, validator_for  # noqa: F401

TOPIC = "sim.run.v1"
T0 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)


def info(run_id: str, status: str = "running", rows: int = 0) -> RunInfo:
    return RunInfo(
        run_id=run_id,
        status=status,  # type: ignore[arg-type]
        seed=42,
        config_hash="a" * 64,
        schema_version="3",
        scenario_id="scenario-1",
        mode="accelerated",
        speed="max",
        start_utc=T0,
        days=2,
        rops=rows // 306,
        rows=rows,
        event_time=T0,
    )


def ev(run_id: str, status: str = "running", rows: int = 0, name: str | None = None) -> dict:
    return info(run_id, status, rows).event(name)


@dataclass
class FakeMsg:
    value_: bytes
    offset_: int
    headers_: list[tuple[str, bytes]] = field(default_factory=list)

    def error(self) -> None:
        return None

    def value(self) -> bytes:
        return self.value_

    def headers(self) -> list[tuple[str, bytes]]:
        return self.headers_

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return self.offset_


class FakeConsumer:
    """One partition holding the messages; serves them after assign()."""

    def __init__(self, messages: list[tuple[dict | bytes, str | None]]) -> None:
        self.msgs = [
            FakeMsg(
                m if isinstance(m, bytes) else json.dumps(m).encode(),
                i,
                [(ORIGIN_HEADER, o.encode())] if o else [],
            )
            for i, (m, o) in enumerate(messages)
        ]
        self.assigned: list[Any] = []
        self.closed = False
        self._i = 0

    def list_topics(self, topic: str, timeout: float) -> Any:
        part = type("T", (), {"error": None, "partitions": {0: None}})()
        return type("M", (), {"topics": {topic: part}})()

    def get_watermark_offsets(self, tp: Any, timeout: float) -> tuple[int, int]:
        return 0, len(self.msgs)

    def assign(self, tps: list[Any]) -> None:
        self.assigned = tps

    def poll(self, timeout: float) -> FakeMsg | None:
        assert self.assigned, "poll before assign"
        if self._i >= len(self.msgs):
            return None
        self._i += 1
        return self.msgs[self._i - 1]

    def close(self) -> None:
        self.closed = True


def test_only_runs_whose_last_event_is_running_and_from_the_service() -> None:
    events = [
        (ev("done"), SERVICE_ORIGIN),
        (ev("done", "completed", 900), SERVICE_ORIGIN),
        (ev("dead", rows=0), SERVICE_ORIGIN),
        (ev("dead", rows=0, name="speed_changed"), SERVICE_ORIGIN),
        (ev("backfill-job"), None),  # no origin header: a backfill Job or an older event
        (ev("other"), "something-else"),
        (ev("old-interrupted"), SERVICE_ORIGIN),
        (ev("old-interrupted", "interrupted"), SERVICE_ORIGIN),
        (ev("reused", "stopped"), SERVICE_ORIGIN),
        (ev("reused"), SERVICE_ORIGIN),  # run id reused after drop-run: the last event counts
    ]
    out = unfinished_runs(events)
    assert [e["run_id"] for e in out] == ["dead", "reused"]
    assert out[0]["event"] == "speed_changed"


def test_interrupted_event_keeps_the_run_fields_and_is_schema_valid() -> None:
    last = ev("dead", rows=612)
    assert "runtime" in last
    now = datetime(2026, 12, 30, 9, 30, tzinfo=UTC)
    out = interrupted_event(last, now)
    validator_for("run").validate(out)
    assert out["event"] == "run_interrupted" and out["status"] == "interrupted"
    assert out["event_time"] == "2026-12-30T09:30:00.000+00:00"
    assert "runtime" not in out
    for k in ("run_id", "seed", "config_hash", "mode", "speed", "start_utc", "days", "rows"):
        assert out[k] == last[k]


def test_read_run_events_reads_to_the_end_with_the_origin_header() -> None:
    c = FakeConsumer([(ev("a"), SERVICE_ORIGIN), (b"not json", None), (ev("b"), None)])
    out = read_run_events(c, TOPIC, timeout=5)
    assert [(e["run_id"], o) for e, o in out] == [("a", SERVICE_ORIGIN), ("b", None)]
    assert c.assigned and c.assigned[0].topic == TOPIC


def test_read_run_events_of_an_empty_topic() -> None:
    assert read_run_events(FakeConsumer([]), TOPIC, timeout=5) == []


def test_mark_interrupted_publishes_one_event_per_dead_run(scn, caplog) -> None:  # noqa: F811
    p = FakeProducer()
    w = KafkaWriter(
        "unused:9092", scn.output.kafka.topics, RESOLVED, producer=p, origin=SERVICE_ORIGIN
    )
    c = FakeConsumer(
        [
            (ev("dead", rows=3060), SERVICE_ORIGIN),
            (ev("ok"), SERVICE_ORIGIN),
            (ev("ok", "completed"), SERVICE_ORIGIN),
        ]
    )
    with caplog.at_level("WARNING"):
        assert mark_interrupted("unused:9092", TOPIC, w, consumer=c) == ["dead"]
    sent = p.topic(TOPIC)
    assert len(sent) == 1 and sent[0]["key"] == b"dead"
    body = json.loads(sent[0]["value"])
    validator_for("run").validate(body)
    assert (body["status"], body["rows"]) == ("interrupted", 3060)
    assert sent[0]["headers"][ORIGIN_HEADER] == b"service"
    assert "run dead was left running by the previous simulator process" in caplog.text
    assert not c.closed  # a consumer passed in is the caller's to close


def test_nothing_to_mark(scn) -> None:  # noqa: F811
    p = FakeProducer()
    w = KafkaWriter("unused:9092", scn.output.kafka.topics, RESOLVED, producer=p)
    c = FakeConsumer([(ev("ok", "completed"), SERVICE_ORIGIN)])
    assert mark_interrupted("unused:9092", TOPIC, w, consumer=c) == []
    assert p.messages == []


@pytest.mark.parametrize("origin", [SERVICE_ORIGIN, None])
def test_origin_header_only_on_run_events(scn, origin) -> None:  # noqa: F811
    p = FakeProducer()
    w = KafkaWriter("unused:9092", scn.output.kafka.topics, RESOLVED, producer=p, origin=origin)
    w.start_run(info("r1"), [])
    w.write([{"meas_obj_ldn": "x"}])
    w.flush()
    run_headers = p.topic(TOPIC)[0]["headers"]
    pm_headers = p.topic("ran.pm.v1")[0]["headers"]
    assert ORIGIN_HEADER not in pm_headers
    if origin:
        assert run_headers[ORIGIN_HEADER] == origin.encode()
    else:
        assert ORIGIN_HEADER not in run_headers


def test_the_producer_queue_is_bounded_below_the_pod_limit() -> None:
    """A broker outage fills the local queue: it must stay far below the sim pod's 2.5 GiB
    limit next to the engine's ~1.6 GiB (an OOMKill leaves the run interrupted)."""
    c = producer_config("x:9092")
    assert c["queue.buffering.max.kbytes"] <= 256 * 1024
    assert c["queue.buffering.max.messages"] <= 200_000
