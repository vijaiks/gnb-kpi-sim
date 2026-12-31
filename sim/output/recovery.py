"""Mark runs that the simulator service's previous process left running as interrupted.

A run whose process ended without run_completed / run_stopped / run_failed (pod restart,
OOMKilled, host reboot) would stay ``running`` in sim_runs for ever. On startup the service
reads its own lifecycle topic (sim.run.v1, key run_id) from the beginning, keeps the last event
of each run, and publishes ``run_interrupted`` (status ``interrupted``) for every run whose last
event is still ``running`` and came from the service (header ``sim.origin: service``). The
service runs one pod with the Recreate strategy, so at startup none of its runs is active.

Runs of a backfill Job (no origin header) and run events written before the header existed are
left alone: ``make drop-run FORCE=1`` removes such a run. A run older than the topic retention
(30 days) is no longer seen.

The simulator reads only its own output topic here; consumers still never call into it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sim.output.kafka import ORIGIN_HEADER, KafkaWriter

log = logging.getLogger(__name__)

SERVICE_ORIGIN = "service"
FINISHED = ("completed", "stopped", "failed", "interrupted")


def unfinished_runs(
    events: Iterable[tuple[dict[str, Any], str | None]], origin: str = SERVICE_ORIGIN
) -> list[dict[str, Any]]:
    """Last event of every run whose last event is still running and came from ``origin``.

    events: (sim.run.v1 value, sim.origin header or None) in topic order."""
    last: dict[str, tuple[dict[str, Any], str | None]] = {}
    for ev, ev_origin in events:
        run_id = ev.get("run_id")
        if isinstance(run_id, str) and run_id:
            last[run_id] = (ev, ev_origin)
    return [ev for ev, o in last.values() if ev.get("status") == "running" and o == origin]


def interrupted_event(last: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """run_interrupted from a run's last event: same run fields, rops and rows as last reported
    (the process died before it could report more), event_time now."""
    ev = {k: v for k, v in last.items() if k != "runtime"}  # runtime: run_started only
    ev["event"] = "run_interrupted"
    ev["status"] = "interrupted"
    ev["event_time"] = (now or datetime.now(UTC)).isoformat(timespec="milliseconds")
    return ev


def read_run_events(
    consumer: Any, topic: str, timeout: float = 30.0
) -> list[tuple[dict[str, Any], str | None]]:
    """Every event on ``topic`` from the beginning to its current end, with its sim.origin
    header. consumer: a confluent_kafka.Consumer (assign only: no group join, no commits)."""
    import json
    import time

    from confluent_kafka import OFFSET_BEGINNING, TopicPartition

    meta = consumer.list_topics(topic, timeout=timeout)
    if topic not in meta.topics or meta.topics[topic].error is not None:
        raise RuntimeError(f"topic {topic} not readable: {meta.topics.get(topic)}")
    ends: dict[int, int] = {}
    for p in meta.topics[topic].partitions:
        low, high = consumer.get_watermark_offsets(TopicPartition(topic, p), timeout=timeout)
        if high > low:
            ends[p] = high
    if not ends:
        return []
    consumer.assign([TopicPartition(topic, p, OFFSET_BEGINNING) for p in ends])
    out: list[tuple[dict[str, Any], str | None]] = []
    pending = dict(ends)
    deadline = time.monotonic() + timeout
    while pending:
        if time.monotonic() > deadline:
            raise TimeoutError(f"reading {topic}: partitions {sorted(pending)} not read to the end")
        msg = consumer.poll(1.0)
        if msg is None:
            continue
        if msg.error():
            raise RuntimeError(f"reading {topic}: {msg.error()}")
        origin = None
        for k, v in msg.headers() or []:
            if k == ORIGIN_HEADER and v is not None:
                origin = v.decode("utf-8", "replace")
        try:
            value = json.loads(msg.value())
        except (TypeError, ValueError):
            value = None
        if isinstance(value, dict):
            out.append((value, origin))
        p = msg.partition()
        if p in pending and msg.offset() + 1 >= pending[p]:
            del pending[p]
    return out


def mark_interrupted(
    bootstrap_servers: str, topic: str, writer: KafkaWriter, consumer: Any | None = None
) -> list[str]:
    """Publish run_interrupted for the service's unfinished runs; returns their run ids."""
    own = consumer is None
    if consumer is None:
        from confluent_kafka import Consumer

        consumer = Consumer(
            {
                "bootstrap.servers": bootstrap_servers,
                "group.id": "sim-recovery",  # required by librdkafka; assign() never joins it
                "enable.auto.commit": False,
                "enable.partition.eof": False,
            }
        )
    try:
        events = read_run_events(consumer, topic)
    finally:
        if own:
            consumer.close()
    runs = unfinished_runs(events)
    if runs:
        writer.publish_run_events([interrupted_event(ev) for ev in runs])
        for ev in runs:
            log.warning(
                "run %s was left running by the previous simulator process (last event %s at "
                "%s, %s rows): published run_interrupted",
                ev["run_id"],
                ev.get("event"),
                ev.get("event_time"),
                ev.get("rows"),
            )
    return [ev["run_id"] for ev in runs]
