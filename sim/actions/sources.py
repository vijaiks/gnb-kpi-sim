"""Where a run gets its control requests from, and where its control results go.

- KafkaSource: live, from rapp.action.v1 (record_type control, this run_id), read from the
  earliest offset by a consumer of its own; requests that arrive while ROP k is pending are
  decided at ROP k.
- ReplaySource: an action log (the run's control_result records, JSON lines): every applied
  request again at its effective ROP, so the run's PM records are bit-identical to the run that
  wrote the log (tests/test_actions.py).
- ScriptedSource: requests by ROP index (tests).
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from sim.actions.handler import iso_z

log = logging.getLogger("sim.actions")

REQUEST_FIELDS = (
    "action_id",
    "action_type",
    "run_id",
    "rapp_id",
    "rapp_version",
    "target_dn",
    "cell_id",
    "gnb_id",
    "episode_id",
    "data_time",
)


class ActionSource(Protocol):
    replay: bool

    def poll(self, minute: int, rop_begin: datetime) -> list[dict[str, Any]]:
        """Requests to decide at ROP `minute` (begin time rop_begin), in decision order."""
        ...

    def close(self) -> None: ...


def decision_order(reqs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Requests seen together are decided in a fixed order (not arrival order across
    partitions): data_time, target_dn, action_type, action_id."""
    return sorted(
        reqs, key=lambda r: (r["data_time"], r["target_dn"], r["action_type"], r["action_id"])
    )


@dataclass
class ScriptedSource:
    by_minute: dict[int, list[dict[str, Any]]]
    replay: bool = False

    def poll(self, minute: int, rop_begin: datetime) -> list[dict[str, Any]]:
        return decision_order(self.by_minute.get(minute, []))

    def close(self) -> None:
        pass


@dataclass
class ReplaySource:
    """Applied requests of an action log, keyed by effective_rop (ISO 8601 UTC)."""

    run_id: str
    by_rop: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    replay: bool = True

    @classmethod
    def from_results(cls, results: Iterable[dict[str, Any]], run_id: str) -> ReplaySource:
        src = cls(run_id)
        seen: set[str] = set()
        for r in results:
            if r.get("record_type") != "control_result" or r.get("status") != "applied":
                continue
            if r["action_id"] in seen:
                continue
            seen.add(r["action_id"])
            req = {k: r[k] for k in REQUEST_FIELDS}
            req.update(record_type="control", run_id=run_id)
            if r.get("reason"):  # an overload wake must replay as one (never rate_limited)
                req["reason"] = r["reason"]
            src.by_rop.setdefault(r["effective_rop"], []).append(req)
        return src

    @classmethod
    def from_file(cls, path: str | Path, run_id: str) -> ReplaySource:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        return cls.from_results((json.loads(x) for x in lines if x.strip()), run_id)

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.by_rop.values())

    def poll(self, minute: int, rop_begin: datetime) -> list[dict[str, Any]]:
        return decision_order(self.by_rop.get(iso_z(rop_begin), []))

    def close(self) -> None:
        pass


class KafkaSource:
    """Consumes rapp.action.v1 in a background thread; poll() drains what has arrived."""

    replay = False

    def __init__(
        self,
        bootstrap_servers: str,
        topic: str,
        run_id: str,
        validate: Callable[[dict[str, Any]], None] | None = None,
        consumer: Any | None = None,
    ) -> None:
        if consumer is None:
            from confluent_kafka import Consumer

            consumer = Consumer(
                {
                    "bootstrap.servers": bootstrap_servers,
                    # a group of its own: every run reads the topic from the start
                    "group.id": f"sim-actions-{run_id}-{uuid.uuid4().hex[:8]}",
                    "auto.offset.reset": "earliest",
                    "enable.auto.commit": False,
                }
            )
        self._c = consumer
        self._c.subscribe([topic])
        self._run_id = run_id
        self._validate = validate
        self._q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="action-consumer", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            msg = self._c.poll(0.2)
            if msg is None:
                continue
            if msg.error():
                log.warning("action consumer: %s", msg.error())
                continue
            self.offer(msg.value())

    def offer(self, value: bytes | str) -> None:
        """One message value: queued if it is a control request of this run."""
        try:
            rec = json.loads(value)
        except (TypeError, ValueError):
            log.warning("action consumer: not JSON, skipped")
            return
        if rec.get("record_type") != "control" or rec.get("run_id") != self._run_id:
            return
        if self._validate is not None:
            try:
                self._validate(rec)
            except ValueError as err:
                log.warning("action consumer: invalid control request skipped: %s", err)
                return
        self._q.put(rec)

    def poll(self, minute: int, rop_begin: datetime) -> list[dict[str, Any]]:
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                return decision_order(out)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)
        self._c.close()
