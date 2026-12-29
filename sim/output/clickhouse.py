"""Write PM records straight to ClickHouse table pm_1m (``--output clickhouse``).

Phase 2 default is Kafka (sim/output/kafka.py); this direct path stays for tests and debugging.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sim.output.base import RUN_COLUMNS, RunInfo, check_run_id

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
    "rel_ldn",  # NRCellRelation measurements of an NRCellCU record (migration 021)
    "rel_counters",
)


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
        [r["meas_obj_ldn"] for r in rec.get("relations", [])],
        [{k: float(v) for k, v in r["measurements"].items()} for r in rec.get("relations", [])],
    )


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
        self.labels = 0
        for t in (table, runs_table):
            exists = self._client.command(f"EXISTS TABLE {t}")
            if str(exists).strip() != "1":
                raise RuntimeError(f"table {database}.{t} does not exist: run `make migrate` first")

    def start_run(self, info: RunInfo, topology: list[dict[str, Any]]) -> None:
        """Forget the run (sim_runs row, then pm_1m partition) so a re-run replaces it."""
        run_id = check_run_id(info.run_id)  # validated, so the literals cannot inject SQL
        self._client.command(f"DELETE FROM {self._runs_table} WHERE run_id = '{run_id}'")
        self._client.command(f"ALTER TABLE {self._table} DROP PARTITION '{run_id}'")
        self._insert_run(info)

    def flush(self) -> None:
        pass

    @property
    def delivered(self) -> int:
        return self.rows

    def write(self, records: list[dict[str, Any]]) -> int:
        rows = [record_to_row(r) for r in records]
        self._client.insert(self._table, rows, column_names=list(COLUMNS))
        self.rows += len(rows)
        return len(rows)

    def write_events(self, labels: list[dict[str, Any]]) -> int:
        """Labels are counted, not stored: ran_events in ClickHouse is filled from ran.event.v1
        (Kafka output); the direct output writes PM records and the run record only."""
        self.labels += len(labels)
        return len(labels)

    def update_run(self, info: RunInfo, event: str) -> None:
        """Mid-run state change (e.g. speed_changed): a newer sim_runs row."""
        self._insert_run(info)

    def finish_run(self, info: RunInfo) -> None:
        """Record the final state (called after every pm_1m row of the run is written)."""
        self._insert_run(info)

    def _insert_run(self, info: RunInfo) -> None:
        self._client.insert(self._runs_table, [info.row()], column_names=list(RUN_COLUMNS))

    def close(self) -> None:
        self._client.close()
