"""Golden run: a 1-day Parquet run whose canonical checksum is committed (no cluster needed).

    python -m sim.tools.golden check     # CI job golden, make golden-check
    python -m sim.tools.golden update    # make golden-update, after an intended model change

Both run the simulator with the parameters in the golden file (backfill, --validate all, so
every record passes the JSON schema), then check that the Parquet files read back with the
expected Arrow schemas and row counts. The PM row count comes from the config (objects per ROP
x ROPs per day x days), not from the golden file. ``check`` compares the checksums with the
golden file and exits 1 on any difference; ``update`` rewrites it.

The checksum is over canonical records, not Parquet bytes (those change with the pyarrow
version and encoding): PM rows sorted by (meas_obj_ldn, begin_time), labels by (fault_id,
phase), without ``published_at`` (wall clock of publishing, not simulated data); each row is
JSON with sorted keys, no spaces, begin_time as ISO 8601 UTC, and every
float written as format(x, ".17g") (a string, so the JSON float formatting never matters);
one line per row, SHA-256 over all lines. ``pm_base`` is the same digest without the
NRCellRelation columns (rel_ldn, rel_counters): the pm_1m columns before v0.3.0. When only
relation output changes, ``pm`` changes and ``pm_base`` must not (every other value of every
record is bit-identical). The output for a seed depends on the numpy version
(docs/reproducibility.md): moving to another numpy minor version means running ``update`` in
the same PR.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from sim.config import parse_scenario, read_config
from sim.output.base import runtime_versions
from sim.output.parquet import (
    EVENT_FILE,
    EVENT_SCHEMA,
    PM_FILE,
    PM_SCHEMA,
    RUN_FILE,
    read_back_schema,
)
from sim.output.topology import topology_records
from sim.run import main as sim_main
from sim.topology import build_topology

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN = REPO_ROOT / "tests/golden/scn1-1d.json"
BATCH = 20_000
RELATION_COLUMNS = ["rel_ldn", "rel_counters"]  # added in v0.3.0 (pm-record schema version 3)
DIGESTS = ("pm", "pm_base", "events")
WALL_CLOCK = frozenset({"published_at"})  # label fields set from the wall clock, not the seed


def canon(v: Any) -> Any:
    """Canonical JSON value: floats as fixed-format strings, datetimes as ISO UTC, maps sorted."""
    if isinstance(v, float):
        return format(v, ".17g")
    if isinstance(v, datetime):
        return v.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(v, dict):
        return {str(k): canon(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        if v and all(isinstance(x, tuple) and len(x) == 2 for x in v):  # Arrow map as pairs
            return {str(k): canon(x) for k, x in v}
        return [canon(x) for x in v]
    return v


def canonical_lines(rows: Iterator[dict[str, Any]]) -> Iterator[bytes]:
    for r in rows:
        yield json.dumps(canon(r), sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _rows(table: pa.Table) -> Iterator[dict[str, Any]]:
    for off in range(0, table.num_rows, BATCH):
        yield from table.slice(off, BATCH).to_pylist()


def pm_digest(table: pa.Table) -> str:
    t = table.sort_by([("meas_obj_ldn", "ascending"), ("begin_time", "ascending")])
    h = hashlib.sha256()
    for line in canonical_lines(_rows(t)):
        h.update(line)
    return h.hexdigest()


def event_digest(table: pa.Table) -> str:
    t = table.sort_by([("fault_id", "ascending"), ("phase", "ascending")])
    labels = (
        {k: v for k, v in json.loads(r["label"]).items() if k not in WALL_CLOCK} for r in _rows(t)
    )
    h = hashlib.sha256()
    for line in canonical_lines(labels):
        h.update(line)
    return h.hexdigest()


def expected_pm_rows(config: Path, days: int) -> int:
    scn = parse_scenario(read_config(config))
    objects = len(topology_records(scn, build_topology(scn), "x", "0" * 64, ""))
    return objects * (86_400 // scn.pm.granularity_sec) * days


def read_back(out: Path, expected_rows: int) -> tuple[pa.Table, pa.Table, list[str]]:
    """Read the run's files; problems = schema, row-count or run-status differences."""
    problems = []
    for name, schema in ((PM_FILE, PM_SCHEMA), (EVENT_FILE, EVENT_SCHEMA)):
        got, want = pq.read_schema(out / name), read_back_schema(schema)
        if not got.equals(want):
            problems.append(f"{name} schema differs:\n{got}\nexpected:\n{want}")
    rows = pq.ParquetFile(out / PM_FILE).metadata.num_rows
    if rows != expected_rows:
        problems.append(f"pm.parquet has {rows} rows, expected {expected_rows} (from the config)")
    run = json.loads((out / RUN_FILE).read_text())["finished"]
    if run["status"] != "completed" or run["rows"] != expected_rows:
        problems.append(f"run.json: status {run['status']}, rows {run['rows']}")
    return pq.read_table(out / PM_FILE), pq.read_table(out / EVENT_FILE), problems


def run_golden(golden: dict[str, Any], out: Path) -> dict[str, Any]:
    """Run the simulator as the golden file says; return the measured golden values."""
    config = REPO_ROOT / golden["config"]
    argv = [
        "--config", str(config), "--mode", "backfill", "--days", str(golden["days"]),
        "--run-id", golden["run_id"], "--validate", "all", "--output", "parquet",
        "--out", str(out), "--schemas", str(REPO_ROOT),
    ]  # fmt: skip
    rc = sim_main(argv)
    if rc != 0:
        raise SystemExit(f"simulator run failed (exit {rc})")
    expected = expected_pm_rows(config, golden["days"])
    pm, events, problems = read_back(out, expected)
    if problems:
        raise SystemExit("read-back check failed:\n" + "\n".join(problems))
    print(f"read back: pm.parquet {pm.num_rows} rows, events.parquet {events.num_rows} rows,")
    print("  schemas as expected; every record schema-validated (--validate all)")
    return {
        "pm": {"rows": pm.num_rows, "sha256": pm_digest(pm)},
        "pm_base": {"rows": pm.num_rows, "sha256": pm_digest(pm.drop_columns(RELATION_COLUMNS))},
        "events": {"rows": events.num_rows, "sha256": event_digest(events)},
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m sim.tools.golden", description=__doc__.split("\n")[0]
    )
    p.add_argument("command", choices=["check", "update"])
    p.add_argument("--golden", type=Path, default=GOLDEN)
    p.add_argument("--out", type=Path, help="keep the Parquet files here (default: temp dir)")
    a = p.parse_args(argv)
    golden = json.loads(a.golden.read_text())
    with tempfile.TemporaryDirectory(prefix="golden-") as tmp:
        got = run_golden(golden, a.out or Path(tmp))
    if a.command == "update":
        golden.update(got, numpy=runtime_versions()["numpy"])
        a.golden.write_text(json.dumps(golden, indent=2) + "\n")
        print(f"updated {a.golden.relative_to(REPO_ROOT)}: {json.dumps(got)}")
        return 0
    bad = [k for k in DIGESTS if got[k] != golden[k]]
    for k in DIGESTS:
        print(f"{'FAIL' if k in bad else 'PASS'}  {k:7s} rows {got[k]['rows']}  {got[k]['sha256']}")
    if bad:
        print(f"golden:   {json.dumps({k: golden[k] for k in bad})}", file=sys.stderr)
        print(
            f"numpy here {runtime_versions()['numpy']}, golden made with {golden.get('numpy')}. "
            "Intended model change: make golden-update and commit tests/golden/.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
