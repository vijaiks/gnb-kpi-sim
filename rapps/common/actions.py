"""rapp.action.v1 records of rApps (schemas/rapp-action.schema.json) and where they go.

Ids are deterministic (uuid5 in NAMESPACE, fields joined by '|'), so a replay of the same run
by the same rApp version produces the same ids, and ClickHouse keeps the first record of each
id. The rApp version is part of every id, so two versions replayed on one run do not collide:
  alert       action_id  = rapp_id|rapp_version|run_id|target_dn|action_type|episode_start
  control     action_id  = rapp_id|rapp_version|run_id|target_dn|action_type|data_time
  episode_id             = rapp_id|rapp_version|run_id|target_dn|episode|<episode start>
Every record is validated against the schema before it is written.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TextIO

import jsonschema

NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "gnb-kpi-sim:rapp.action.v1")
TOPIC = "rapp.action.v1"


def uid(*parts: str) -> str:
    return str(uuid.uuid5(NAMESPACE, "|".join(parts)))


def ts(dt: datetime) -> str:
    """Minute time as in PM records: 2026-02-13T16:59:00Z."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_ms() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def episode_id(
    rapp_id: str, rapp_version: str, run_id: str, target_dn: str, start: datetime
) -> str:
    return uid(rapp_id, rapp_version, run_id, target_dn, "episode", ts(start))


def alert(
    *,
    rapp_id: str,
    rapp_version: str,
    run_id: str,
    action_type: str,
    target_dn: str,
    cell_id: str,
    gnb_id: int,
    episode_start: datetime,
    data_time: datetime,
    confidence: str,
    evidence: dict[str, Any],
    recommended_action: str | None,
    published_at: str,
) -> dict[str, Any]:
    start = ts(episode_start)
    return {
        "record_type": "alert",
        "action_id": uid(rapp_id, rapp_version, run_id, target_dn, action_type, start),
        "action_type": action_type,
        "run_id": run_id,
        "rapp_id": rapp_id,
        "rapp_version": rapp_version,
        "producer": rapp_id,
        "target_dn": target_dn,
        "cell_id": cell_id,
        "gnb_id": gnb_id,
        "episode_id": episode_id(rapp_id, rapp_version, run_id, target_dn, episode_start),
        "data_time": ts(data_time),
        "published_at": published_at,
        "episode_start": start,
        "confidence": confidence,
        "evidence": evidence,
        "recommended_action": recommended_action,
    }


def control(
    *,
    rapp_id: str,
    rapp_version: str,
    run_id: str,
    action_type: str,
    target_dn: str,
    cell_id: str,
    gnb_id: int,
    episode_start: datetime,
    data_time: datetime,
    reason: str,
    evidence: dict[str, Any],
    published_at: str,
) -> dict[str, Any]:
    """A control request (cell_sleep / cell_wake). episode_start: data_time of the cell_sleep
    that opened the episode (the cell_sleep itself: its own data_time)."""
    t = ts(data_time)
    return {
        "record_type": "control",
        "action_id": uid(rapp_id, rapp_version, run_id, target_dn, action_type, t),
        "action_type": action_type,
        "run_id": run_id,
        "rapp_id": rapp_id,
        "rapp_version": rapp_version,
        "producer": rapp_id,
        "target_dn": target_dn,
        "cell_id": cell_id,
        "gnb_id": gnb_id,
        "episode_id": episode_id(rapp_id, rapp_version, run_id, target_dn, episode_start),
        "data_time": t,
        "published_at": published_at,
        "reason": reason,
        "evidence": evidence,
    }


def default_schema_path() -> Path:
    for root in (Path.cwd(), Path(__file__).resolve().parents[2]):
        p = root / "schemas" / "rapp-action.schema.json"
        if p.exists():
            return p
    raise FileNotFoundError("schemas/rapp-action.schema.json not found")


class Validator:
    def __init__(self, schema_path: Path | None = None) -> None:
        schema = json.loads((schema_path or default_schema_path()).read_text(encoding="utf-8"))
        self._v = jsonschema.Draft7Validator(schema, format_checker=jsonschema.FormatChecker())

    def check(self, rec: dict[str, Any]) -> None:
        errors = sorted(self._v.iter_errors(rec), key=lambda e: list(e.path))
        if errors:
            raise ValueError(f"invalid rapp.action.v1 record: {errors[0].message}")


class Sink(Protocol):
    def write(self, rec: dict[str, Any]) -> None: ...
    def close(self) -> None: ...


class ListSink:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def write(self, rec: dict[str, Any]) -> None:
        self.records.append(rec)

    def close(self) -> None:
        pass


class JsonlSink:
    """One JSON record per line (a file, or stdout)."""

    def __init__(self, out: TextIO | None = None) -> None:
        self._out = out or sys.stdout

    def write(self, rec: dict[str, Any]) -> None:
        self._out.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self._out.flush()


class KafkaSink:
    """rapp.action.v1, key target_dn, schema headers as the simulator's records carry them."""

    def __init__(self, bootstrap_servers: str, headers: list[tuple[str, bytes]]) -> None:
        from confluent_kafka import Producer

        from sim.output.kafka import producer_config

        self._p = Producer(producer_config(bootstrap_servers))
        self._headers = headers
        self._errors: list[str] = []
        self.delivered = 0

    def _cb(self, err: Any, _msg: Any) -> None:
        if err is not None:
            self._errors.append(str(err))
        else:
            self.delivered += 1

    def write(self, rec: dict[str, Any]) -> None:
        value = json.dumps(rec, separators=(",", ":"), ensure_ascii=False).encode()
        self._p.produce(
            TOPIC,
            key=rec["target_dn"].encode(),
            value=value,
            headers=self._headers,
            on_delivery=self._cb,
        )
        self._p.poll(0)

    def close(self) -> None:
        left = self._p.flush(60)
        if left or self._errors:
            raise RuntimeError(f"{left} records undelivered, errors: {self._errors[:3]}")


def kafka_sink_from_env(env: Callable[[str, str | None], str | None]) -> KafkaSink:
    """KafkaSink with registry headers (SCHEMA_REGISTRY_URL) or the schema hash only."""
    from sim.output.kafka import LocalSchema, schema_headers
    from sim.tools.schema_registry import Manifest, Registry, resolve, sha256

    root = default_schema_path().parent
    url = env("SCHEMA_REGISTRY_URL", None)
    if url:
        resolved = resolve(Registry(url), Manifest.load(root / "registry.json"), root)["action"]
        headers = schema_headers(resolved)
    else:
        text = (root / "rapp-action.schema.json").read_text(encoding="utf-8")
        headers = schema_headers(LocalSchema(sha256(text)))
    return KafkaSink(env("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092") or "", headers)
