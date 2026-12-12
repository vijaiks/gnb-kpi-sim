"""Write PM records to ClickHouse table pm_1m (clickhouse/migrations/001_pm_1m.sql)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

COLUMNS = (
    "begin_time",
    "granularity_sec",
    "run_id",
    "seed",
    "gnb_id",
    "meas_obj_class",
    "meas_obj_ldn",
    "cell_id",
    "persona",
    "suspect",
    "counters",
    "dists",
    "vendor_ext",
    "active_faults",
)
RUN_COLUMNS = (
    "run_id",
    "seed",
    "config_hash",
    "schema_version",
    "scenario_id",
    "start_utc",
    "days",
    "rows",
)
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(
            f"invalid run id {run_id!r}: use 1-64 of A-Z a-z 0-9 _ . - (starting alphanumeric)"
        )
    return run_id


def record_to_row(rec: dict[str, Any]) -> tuple:
    """Map a schema-format PM record to a pm_1m row (column order = COLUMNS)."""
    counters: dict[str, float] = {}
    dists: dict[str, list[int]] = {}
    for name, value in rec["measurements"].items():
        if isinstance(value, list):
            dists[name] = value
        else:
            counters[name] = float(value)
    return (
        datetime.fromisoformat(rec["begin_time"]),
        rec["granularity_sec"],
        rec["run_id"],
        rec["seed"],
        rec["gnb_id"],
        rec["meas_obj_class"],
        rec["meas_obj_ldn"],
        rec.get("cell_id", ""),
        rec.get("persona", ""),
        1 if rec.get("suspect") else 0,
        counters,
        dists,
        {k: float(v) for k, v in rec.get("vendor_ext", {}).items()},
        list(rec.get("active_faults", [])),
    )


@dataclass(frozen=True)
class RunInfo:
    """One sim_runs row (clickhouse/migrations/002_sim_runs.sql); field order = RUN_COLUMNS."""

    run_id: str
    seed: int
    config_hash: str
    schema_version: str
    scenario_id: str
    start_utc: datetime
    days: int
    rows: int


class Writer(Protocol):
    def prepare_run(self, run_id: str) -> None: ...
    def write(self, records: list[dict[str, Any]]) -> int: ...
    def finish_run(self, info: RunInfo) -> None: ...
    def close(self) -> None: ...


class NullWriter:
    """Discards records (``--output none``), counting rows."""

    def __init__(self) -> None:
        self.rows = 0

    def prepare_run(self, run_id: str) -> None:
        check_run_id(run_id)

    def write(self, records: list[dict[str, Any]]) -> int:
        self.rows += len(records)
        return len(records)

    def finish_run(self, info: RunInfo) -> None:
        pass

    def close(self) -> None:
        pass


class ClickHouseWriter:
    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        database: str = "default",
        table: str = "pm_1m",
        runs_table: str = "sim_runs",
        client: Any | None = None,
    ) -> None:
        if client is None:
            import clickhouse_connect

            client = clickhouse_connect.get_client(
                host=host, port=port, username=username, password=password, database=database
            )
        self._client = client
        self._table = table
        self._runs_table = runs_table
        self.rows = 0
        for t in (table, runs_table):
            exists = self._client.command(f"EXISTS TABLE {t}")
            if str(exists).strip() != "1":
                raise RuntimeError(f"table {database}.{t} does not exist: run `make migrate` first")

    def prepare_run(self, run_id: str) -> None:
        """Forget the run (sim_runs row, then pm_1m partition) so a re-run replaces it."""
        check_run_id(run_id)  # validated, so the literals below cannot inject SQL
        self._client.command(f"DELETE FROM {self._runs_table} WHERE run_id = '{run_id}'")
        self._client.command(f"ALTER TABLE {self._table} DROP PARTITION '{run_id}'")

    def write(self, records: list[dict[str, Any]]) -> int:
        rows = [record_to_row(r) for r in records]
        self._client.insert(self._table, rows, column_names=list(COLUMNS))
        self.rows += len(rows)
        return len(rows)

    def finish_run(self, info: RunInfo) -> None:
        """Record the completed run (called only after every pm_1m row is written)."""
        row = tuple(getattr(info, c) for c in RUN_COLUMNS)  # no astuple: it deep-copies tzinfo
        self._client.insert(self._runs_table, [row], column_names=list(RUN_COLUMNS))

    def close(self) -> None:
        self._client.close()
