"""Publish PM records, topology and run lifecycle events to Kafka (``--output kafka``).

- ran.pm.v1        key = meas_obj_ldn, value = PM record exactly as schemas/pm-record.schema.json
- ran.topology.v1  key = DN, value = schemas/topology-record.schema.json (compacted topic)
- sim.run.v1       key = run_id, value = schemas/run-event.schema.json
- ran.event.v1     key = fault_id, value = schemas/event-record.schema.json (fault and scenario
                   labels; start and end of one id share a partition, so they stay in order)

Values are compact UTF-8 JSON with no registry prefix, so ClickHouse reads them as plain JSON
(JSONAsString). The schema is named in headers instead, following the Apicurio Registry 3.x
Kafka serde header names (io.apicurio.registry.serde.kafka.headers.KafkaSerdeHeaders):
  apicurio.value.globalId     8-byte big-endian long (as DefaultHeadersHandler writes it; Java
                              consumers set apicurio.registry.use-id=globalId, the 3.x default
                              is contentId)
  apicurio.value.groupId / apicurio.value.artifactId / apicurio.value.version
                              readable: group, artifact and schema version (schemas/registry.json)
  schema.sha256               sha256 of the schema file the record was validated against
Run events (sim.run.v1) from the simulator service also carry ``sim.origin: service``: on
startup the service marks the runs its previous process left running as interrupted, and only
those (sim/output/recovery.py), never a run of a backfill Job or of another producer.
The ids come from the registry at start (sim/tools/schema_registry.resolve), which also checks
that the registered content equals the local schema file. Without a registry (SCHEMA_REGISTRY_URL
unset; local development only) records carry schema.sha256 only; validation against the local
schema files is the same either way.

The producer is idempotent (enable.idempotence, acks=all) with zstd compression.
Delivery is confirmed by callbacks: `delivered` counts acknowledged records and any delivery
error fails the run at the next flush.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sim.output.base import RunInfo, check_run_id
from sim.tools.schema_registry import Resolved

KINDS = ("pm", "topology", "run", "event")
ORIGIN_HEADER = "sim.origin"
OPTIONAL_KINDS = ("action",)  # control_result records (sim/actions), when configured


class DeliveryError(RuntimeError):
    """The broker did not acknowledge one or more records."""


def dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class LocalSchema:
    """A schema known only by its local file (no registry): sha256 of the file."""

    sha256: str


def schema_headers(r: Resolved | LocalSchema) -> list[tuple[str, bytes]]:
    if isinstance(r, LocalSchema):
        return [("schema.sha256", r.sha256.encode())]
    return [
        ("apicurio.value.globalId", struct.pack(">q", r.global_id)),
        ("apicurio.value.groupId", r.group.encode()),
        ("apicurio.value.artifactId", r.artifact.encode()),
        ("apicurio.value.version", r.version.encode()),
        ("schema.sha256", r.sha256.encode()),
    ]


def producer_config(bootstrap_servers: str) -> dict[str, Any]:
    return {
        "bootstrap.servers": bootstrap_servers,
        "enable.idempotence": True,
        "acks": "all",
        "compression.type": "zstd",
        "linger.ms": 20,
        "batch.size": 1_000_000,
        # The local queue is bounded so that a broker outage cannot grow the pod: with 1 GiB
        # the simulator was OOMKilled (2.5 GiB limit) while the broker was frozen for 70 s at
        # speed max (P5.0 d). When the queue is full, produce() waits for deliveries
        # (BufferError loop below), so the run slows down instead.
        "queue.buffering.max.messages": 200_000,
        "queue.buffering.max.kbytes": 262_144,
        "message.timeout.ms": 300_000,
    }


class KafkaWriter:
    def __init__(
        self,
        bootstrap_servers: str,
        topics: dict[str, str],
        schemas: dict[str, Resolved | LocalSchema],
        producer: Any | None = None,
        origin: str | None = None,
    ) -> None:
        """topics: pm / topology / run / event -> topic name; schemas: same keys -> the
        registered schema version (sim.tools.schema_registry.resolve), or LocalSchema when
        there is no registry. origin: value of the sim.origin header on run events (the
        simulator service sets "service"; None: no header)."""
        missing = [k for k in KINDS if k not in topics or k not in schemas]
        if missing:
            raise ValueError(f"Kafka output needs a topic and a registered schema for {missing}")
        if producer is None:
            from confluent_kafka import Producer

            producer = Producer(producer_config(bootstrap_servers))
        self._p = producer
        self._topics = topics
        for kind in KINDS:
            r = schemas[kind]
            if isinstance(r, Resolved) and r.artifact != f"{topics[kind]}-value":
                raise ValueError(
                    f"{kind}: artifact {schemas[kind].artifact} is not for topic {topics[kind]}"
                )
        self._headers = {kind: schema_headers(schemas[kind]) for kind in KINDS}
        if origin:
            self._headers["run"] = [*self._headers["run"], (ORIGIN_HEADER, origin.encode())]
        for kind in OPTIONAL_KINDS:
            if kind in topics and kind in schemas:
                self._headers[kind] = schema_headers(schemas[kind])
        self.rows = 0  # PM records handed to the producer
        self.labels = 0  # ran.event.v1 labels handed to the producer
        self._acked = 0
        self._errors: list[str] = []

    # -- delivery accounting --------------------------------------------------------------------

    def _on_pm_delivery(self, err: Any, _msg: Any) -> None:
        if err is None:
            self._acked += 1
        elif len(self._errors) < 20:
            self._errors.append(str(err))
        else:
            self._errors.append("...")

    def _on_other_delivery(self, err: Any, _msg: Any) -> None:
        if err is not None:
            self._errors.append(str(err))

    @property
    def delivered(self) -> int:
        return self._acked

    def _produce(self, kind: str, key: str, value: bytes, cb: Callable) -> None:
        while True:
            try:
                self._p.produce(
                    self._topics[kind],
                    value=value,
                    key=key.encode("utf-8"),
                    headers=self._headers[kind],
                    on_delivery=cb,
                )
                return
            except BufferError:
                self._p.poll(0.2)  # local queue full: let deliveries drain

    # -- Writer protocol ------------------------------------------------------------------------

    def start_run(self, info: RunInfo, topology: list[dict[str, Any]]) -> None:
        check_run_id(info.run_id)
        for obj in topology:
            self._produce("topology", obj["dn"], dumps(obj), self._on_other_delivery)
        self._produce("run", info.run_id, dumps(info.event()), self._on_other_delivery)
        self.flush()

    def publish_topology(self, topology: list[dict[str, Any]]) -> None:
        """Topology records only (sim.tools.republish_topology), then wait for delivery."""
        for obj in topology:
            check_run_id(obj["run_id"])
            self._produce("topology", obj["dn"], dumps(obj), self._on_other_delivery)
        self.flush()

    def write(self, records: list[dict[str, Any]]) -> int:
        for rec in records:
            self._produce("pm", rec["meas_obj_ldn"], dumps(rec), self._on_pm_delivery)
        self._p.poll(0)
        self.rows += len(records)
        return len(records)

    def write_events(self, labels: list[dict[str, Any]]) -> int:
        for lab in labels:
            self._produce("event", lab["fault_id"], dumps(lab), self._on_other_delivery)
        self._p.poll(0)
        self.labels += len(labels)
        return len(labels)

    def write_actions(self, records: list[dict[str, Any]]) -> int:
        """control_result records on rapp.action.v1, key target_dn; delivered with the next
        flush (the ROP they precede is flushed right after them in a paced run)."""
        if "action" not in self._headers:
            raise ValueError("Kafka output has no 'action' topic or schema")
        for rec in records:
            self._produce("action", rec["target_dn"], dumps(rec), self._on_other_delivery)
        self._p.poll(0)
        return len(records)

    def flush(self, timeout: float = 300.0) -> None:
        remaining = self._p.flush(timeout)
        if remaining:
            raise DeliveryError(f"{remaining} message(s) still unacknowledged after {timeout}s")
        if self._errors:
            raise DeliveryError("Kafka delivery failed: " + "; ".join(self._errors[:5]))

    def update_run(self, info: RunInfo, event: str) -> None:
        """Mid-run event (e.g. speed_changed); delivered with the next flush."""
        self._produce("run", info.run_id, dumps(info.event(event)), self._on_other_delivery)
        self._p.poll(0)

    def finish_run(self, info: RunInfo) -> None:
        self.flush()
        self._produce("run", info.run_id, dumps(info.event()), self._on_other_delivery)
        self.flush()

    def publish_run_events(self, events: list[dict[str, Any]]) -> None:
        """Run events built outside a run (run_interrupted, sim/output/recovery.py), then wait
        for delivery."""
        for ev in events:
            self._produce("run", check_run_id(ev["run_id"]), dumps(ev), self._on_other_delivery)
        self.flush()

    def close(self) -> None:
        self._p.flush(30)
