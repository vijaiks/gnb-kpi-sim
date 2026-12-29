"""Parquet output (``--output parquet --out DIR``): a run as files, no cluster needed.

DIR gets three files:

- ``pm.parquet``: one row per PM record, the pm_1m columns (sim/output/clickhouse.py COLUMNS,
  same split of ``measurements`` into counters and dists); schema PM_SCHEMA.
- ``events.parquet``: one row per fault / scenario label (ran.event.v1), the full label as
  JSON with sorted keys in ``label``; schema EVENT_SCHEMA.
- ``run.json``: the run_started and the final sim.run.v1 events.

Records are validated before they reach the writer, as for every output. The canonical checksum
of a run (independent of Parquet encoding and pyarrow version) is in sim/tools/golden.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from sim.output.base import RunInfo, check_run_id
from sim.output.clickhouse import COLUMNS, record_to_row

PM_SCHEMA = pa.schema(
    [
        ("begin_time", pa.timestamp("ms", tz="UTC")),  # Parquet has no seconds unit
        ("granularity_sec", pa.int32()),
        ("run_id", pa.string()),
        ("seed", pa.int64()),
        ("gnb_id", pa.int32()),
        ("meas_obj_class", pa.string()),
        ("meas_obj_ldn", pa.string()),
        ("cell_id", pa.string()),
        ("persona", pa.string()),
        ("suspect", pa.uint8()),
        ("counters", pa.map_(pa.string(), pa.float64())),
        ("dists", pa.map_(pa.string(), pa.list_(pa.int64()))),
        ("vendor_ext", pa.map_(pa.string(), pa.float64())),
        ("active_faults", pa.list_(pa.string())),
        ("rel_ldn", pa.list_(pa.string())),
        ("rel_counters", pa.list_(pa.map_(pa.string(), pa.float64()))),
    ]
)
assert PM_SCHEMA.names == list(COLUMNS)

EVENT_SCHEMA = pa.schema(
    [
        ("run_id", pa.string()),
        ("fault_id", pa.string()),
        ("phase", pa.string()),
        ("type", pa.string()),
        ("source", pa.string()),
        ("label", pa.string()),
    ]
)

PM_FILE, EVENT_FILE, RUN_FILE = "pm.parquet", "events.parquet", "run.json"


def read_back_schema(schema: pa.Schema) -> pa.Schema:
    """The schema a Parquet file written with ``schema`` reads back as (nested names change)."""
    buf = pa.BufferOutputStream()
    pq.write_table(schema.empty_table(), buf)
    return pq.read_schema(pa.BufferReader(buf.getvalue()))


def _pm_table(records: list[dict[str, Any]]) -> pa.Table:
    cols = list(zip(*(record_to_row(r) for r in records), strict=True))
    arrays = []
    for field, values in zip(PM_SCHEMA, cols, strict=True):
        if pa.types.is_map(field.type):
            values = [list(v.items()) for v in values]
        elif pa.types.is_list(field.type) and pa.types.is_map(field.type.value_type):
            values = [[list(m.items()) for m in v] for v in values]
        arrays.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(arrays, schema=PM_SCHEMA)


def _event_table(labels: list[dict[str, Any]]) -> pa.Table:
    rows = {
        "run_id": [x["run_id"] for x in labels],
        "fault_id": [x["fault_id"] for x in labels],
        "phase": [x["phase"] for x in labels],
        "type": [x["type"] for x in labels],
        "source": [x["source"] for x in labels],
        "label": [json.dumps(x, sort_keys=True, separators=(",", ":")) for x in labels],
    }
    return pa.Table.from_pydict(rows, schema=EVENT_SCHEMA)


class ParquetWriter:
    """Writes a run to DIR (see module docstring); one row group per write() batch."""

    def __init__(self, out_dir: str | Path) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        for name in (PM_FILE, EVENT_FILE, RUN_FILE):
            (self.out_dir / name).unlink(missing_ok=True)  # never mix two runs
        self._pm = pq.ParquetWriter(self.out_dir / PM_FILE, PM_SCHEMA, compression="zstd")
        self._labels: list[dict[str, Any]] = []
        self._started: dict[str, Any] | None = None
        self.rows = 0

    @property
    def delivered(self) -> int:
        return self.rows

    def start_run(self, info: RunInfo, topology: list[dict[str, Any]]) -> None:
        check_run_id(info.run_id)
        self._started = info.event()

    def write(self, records: list[dict[str, Any]]) -> int:
        if records:
            self._pm.write_table(_pm_table(records))
            self.rows += len(records)
        return len(records)

    def write_events(self, labels: list[dict[str, Any]]) -> int:
        self._labels.extend(labels)
        return len(labels)

    def flush(self) -> None:
        pass

    def update_run(self, info: RunInfo, event: str) -> None:
        pass

    def finish_run(self, info: RunInfo) -> None:
        self._pm.close()
        pq.write_table(_event_table(self._labels), self.out_dir / EVENT_FILE, compression="zstd")
        run = {"started": self._started, "finished": info.event()}
        (self.out_dir / RUN_FILE).write_text(json.dumps(run, indent=2, sort_keys=True) + "\n")

    def close(self) -> None:
        self._pm.close()  # idempotent
