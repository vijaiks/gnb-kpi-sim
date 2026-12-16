"""Parquet output (sim/output/parquet.py) and the canonical checksum of the golden run."""

from __future__ import annotations

import json
import math
import threading
from datetime import UTC, datetime

import pyarrow.parquet as pq
import pytest

from sim.config import config_hash, load_scenario, read_config
from sim.output import RecordValidator
from sim.output.base import runtime_versions
from sim.output.parquet import (
    EVENT_FILE,
    EVENT_SCHEMA,
    PM_FILE,
    PM_SCHEMA,
    RUN_FILE,
    ParquetWriter,
    read_back_schema,
)
from sim.run import RunRequest, parse_args, run_simulation, schema_paths
from sim.tools.golden import canon, expected_pm_rows, pm_digest

from .conftest import REPO_ROOT

CONFIG = REPO_ROOT / "config/scenario-1.v2.json"
ROPS = 10


@pytest.fixture(scope="module")
def short_run(tmp_path_factory):
    """ROPS minutes of scenario 1 to Parquet, then stopped."""
    out = tmp_path_factory.mktemp("pq")
    scn = load_scenario(CONFIG)
    stop = threading.Event()

    def progress(info):
        if info.rops >= ROPS:
            stop.set()

    schemas = schema_paths(str(REPO_ROOT))
    summary = run_simulation(
        scn,
        RunRequest(run_id="t-parquet", days=1),
        cfg_hash=config_hash(read_config(CONFIG)),
        validator=RecordValidator(schemas["pm"], mode="all"),
        writer=ParquetWriter(out),
        stop=stop,
        on_progress=progress,
        batch_minutes=1,
    )
    return out, summary


def test_files_read_back_with_the_declared_schemas(short_run) -> None:
    out, _ = short_run
    assert pq.read_schema(out / PM_FILE).equals(read_back_schema(PM_SCHEMA))
    assert pq.read_schema(out / EVENT_FILE).equals(read_back_schema(EVENT_SCHEMA))


def test_one_row_per_record_and_run_json(short_run) -> None:
    out, summary = short_run
    per_rop = expected_pm_rows(CONFIG, 1) // 1440
    assert per_rop == 306
    t = pq.read_table(out / PM_FILE)
    assert t.num_rows == summary.rows == ROPS * per_rop
    assert t.column("begin_time")[0].as_py() == datetime(2026, 1, 5, 8, tzinfo=UTC)
    run = json.loads((out / RUN_FILE).read_text())
    assert run["started"]["runtime"] == runtime_versions()
    assert run["finished"]["status"] == "stopped" and run["finished"]["rows"] == t.num_rows


def test_measurements_split_like_pm_1m(short_run) -> None:
    out, _ = short_run
    row = pq.read_table(out / PM_FILE).slice(0, 1).to_pylist()[0]
    assert row["meas_obj_class"] == "NRCellDU"
    counters, dists = dict(row["counters"]), dict(row["dists"])
    assert "RRU.PrbUsedDl" in counters and isinstance(counters["RRU.PrbUsedDl"], float)
    assert "CARR.WBCQIDist" in dists and all(isinstance(x, int) for x in dists["CARR.WBCQIDist"])


def test_digest_ignores_row_order_but_sees_one_ulp(short_run) -> None:
    out, _ = short_run
    t = pq.read_table(out / PM_FILE).slice(0, 2000)
    base = pm_digest(t)
    assert pm_digest(t.take(list(reversed(range(t.num_rows))))) == base
    rows = t.to_pylist()
    k, v = rows[0]["counters"][0]
    rows[0]["counters"][0] = (k, math.nextafter(v, math.inf))  # one ulp up
    changed = type(t).from_pylist(rows, schema=t.schema)
    assert pm_digest(changed) != base


def test_canonical_values() -> None:
    assert canon(0.1) == "0.10000000000000001" and canon(2.0) == "2"
    assert canon(datetime(2026, 1, 5, 8, tzinfo=UTC)) == "2026-01-05T08:00:00Z"
    assert canon([("b", 1.5), ("a", 2)]) == {"b": "1.5", "a": 2}
    assert canon([1, 2]) == [1, 2]


def test_parquet_output_needs_out_dir() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--config", str(CONFIG), "--run-id", "x", "--days", "1", "--output", "parquet"])


def test_label_digest_ignores_the_publish_wall_clock() -> None:
    from sim.output.parquet import _event_table
    from sim.tools.golden import event_digest

    label = {"run_id": "r", "fault_id": "f", "phase": "start", "type": "t", "source": "random"}
    a = event_digest(_event_table([{**label, "published_at": "2026-12-16T00:00:00+00:00"}]))
    b = event_digest(_event_table([{**label, "published_at": "2026-12-17T09:30:00+00:00"}]))
    c = event_digest(_event_table([{**label, "phase": "end", "published_at": "x"}]))
    assert a == b != c
