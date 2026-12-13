"""Publish PM records, topology and run lifecycle events to Kafka (``--output kafka``).

- ran.pm.v1        key = meas_obj_ldn, value = PM record exactly as schemas/pm-record.schema.json
- ran.topology.v1  key = DN, value = schemas/topology-record.schema.json (compacted topic)
- sim.run.v1       key = run_id, value = schemas/run-event.schema.json

Values are compact UTF-8 JSON with no registry prefix, so ClickHouse reads them as plain JSON
(JSONAsString). The Apicurio artifact is named in headers instead (apicurio.value.groupId /
apicurio.value.artifactId) together with the sha256 of the schema file the record was checked
against. The producer is idempotent (enable.idempotence, acks=all) with zstd compression.
Delivery is confirmed by callbacks: `delivered` counts acknowledged records and any delivery
error fails the run at the next flush.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sim.output.base import RunInfo, check_run_id

SCHEMA_GROUP = "gnb-kpi-sim"


class DeliveryError(RuntimeError):
    """The broker did not acknowledge one or more records."""


def dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def schema_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def producer_config(bootstrap_servers: str) -> dict[str, Any]:
    return {
        "bootstrap.servers": bootstrap_servers,
        "enable.idempotence": True,
        "acks": "all",
        "compression.type": "zstd",
        "linger.ms": 20,
        "batch.size": 1_000_000,
        "queue.buffering.max.messages": 500_000,
        "queue.buffering.max.kbytes": 1_048_576,
        "message.timeout.ms": 300_000,
    }


class KafkaWriter:
    def __init__(
        self,
        bootstrap_servers: str,
        topics: dict[str, str],
        schemas: dict[str, str | Path],
        producer: Any | None = None,
    ) -> None:
        """topics: pm / topology / run -> topic name; schemas: same keys -> schema file."""
        if producer is None:
            from confluent_kafka import Producer

            producer = Producer(producer_config(bootstrap_servers))
        self._p = producer
        self._topics = topics
        self._headers = {
            kind: [
                ("apicurio.value.groupId", SCHEMA_GROUP.encode()),
                ("apicurio.value.artifactId", f"{topics[kind]}-value".encode()),
                ("schema.sha256", schema_sha256(path).encode()),
            ]
            for kind, path in schemas.items()
        }
        self.rows = 0  # PM records handed to the producer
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

    def write(self, records: list[dict[str, Any]]) -> int:
        for rec in records:
            self._produce("pm", rec["meas_obj_ldn"], dumps(rec), self._on_pm_delivery)
        self._p.poll(0)
        self.rows += len(records)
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

    def close(self) -> None:
        self._p.flush(30)
