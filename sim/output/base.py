"""What every output writer shares: the run record (sim_runs / sim.run.v1) and the protocol."""

from __future__ import annotations

import platform
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import numpy as np

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RunStatus = Literal["running", "completed", "stopped", "failed", "interrupted"]

# Column order of default.sim_runs (clickhouse/migrations/005_sim_runs_v2.sql)
RUN_COLUMNS = (
    "run_id",
    "status",
    "seed",
    "config_hash",
    "schema_version",
    "scenario_id",
    "mode",
    "speed",
    "start_utc",
    "days",
    "rops",
    "rows",
    "event_time",
)


def check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(
            f"invalid run id {run_id!r}: use 1-64 of A-Z a-z 0-9 _ . - (starting alphanumeric)"
        )
    return run_id


def runtime_versions() -> dict[str, str]:
    """Python and numpy versions of this process: the output for a seed depends on both."""
    return {"python": platform.python_version(), "numpy": np.__version__}


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class RunInfo:
    """State of a run: one sim_runs row and one sim.run.v1 event (schemas/run-event.schema.json).

    days = 0 means open-ended (realtime until stopped). rops/rows: produced so far; for a
    completed Kafka run, rows counts records the broker acknowledged.
    """

    run_id: str
    status: RunStatus
    seed: int
    config_hash: str
    schema_version: str
    scenario_id: str
    mode: str
    speed: str
    start_utc: datetime
    days: int
    rops: int = 0
    rows: int = 0
    event_time: datetime | None = None

    def at(self, **changes: Any) -> RunInfo:
        """Copy with changes and event_time = now."""
        return replace(self, **changes, event_time=utc_now())

    def row(self) -> tuple:
        return tuple(getattr(self, c) for c in RUN_COLUMNS)  # no astuple: it deep-copies tzinfo

    def event(self, name: str | None = None) -> dict[str, Any]:
        """sim.run.v1 event; the name defaults to the status (run_started while running).

        run_started also carries ``runtime`` (Python and numpy versions; see runtime_versions).
        """
        d = {c: getattr(self, c) for c in RUN_COLUMNS}
        d["event"] = name or (f"run_{self.status}" if self.status != "running" else "run_started")
        d["start_utc"] = self.start_utc.isoformat()
        d["event_time"] = (self.event_time or utc_now()).isoformat(timespec="milliseconds")
        if d["event"] == "run_started":
            d["runtime"] = runtime_versions()
        return d


class Writer(Protocol):
    def start_run(self, info: RunInfo, topology: list[dict[str, Any]]) -> None: ...
    def write(self, records: list[dict[str, Any]]) -> int: ...
    def write_events(self, labels: list[dict[str, Any]]) -> int: ...
    def flush(self) -> None: ...
    def update_run(self, info: RunInfo, event: str) -> None: ...
    def finish_run(self, info: RunInfo) -> None: ...
    def close(self) -> None: ...

    @property
    def delivered(self) -> int: ...


class NullWriter:
    """Discards records (``--output none``), counting rows."""

    def __init__(self) -> None:
        self.rows = 0
        self.labels = 0
        self.runs: list[RunInfo] = []
        self.events: list[str] = []

    def start_run(self, info: RunInfo, topology: list[dict[str, Any]]) -> None:
        check_run_id(info.run_id)
        self.runs.append(info)
        self.events.append(info.event()["event"])

    def update_run(self, info: RunInfo, event: str) -> None:
        self.runs.append(info)
        self.events.append(event)

    def write(self, records: list[dict[str, Any]]) -> int:
        self.rows += len(records)
        return len(records)

    def write_events(self, labels: list[dict[str, Any]]) -> int:
        self.labels += len(labels)
        return len(labels)

    def flush(self) -> None:
        pass

    def finish_run(self, info: RunInfo) -> None:
        self.runs.append(info)
        self.events.append(info.event()["event"])

    def close(self) -> None:
        pass

    @property
    def delivered(self) -> int:
        return self.rows
