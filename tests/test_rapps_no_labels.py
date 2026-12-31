"""rApps never see fault labels, and read data only through the data API.

- The rApp client has no method for /v1/faults, and no rApp source names that path.
- rApps import no database, cache or simulator-internal module (only the Kafka producer
  settings and the schema registry helpers of sim/).
- A full replay of the sleeping-cell rApp through the real data API app requests only
  /v1/runs, /v1/topology and /v1/pm; PM records carry no active_faults.
"""

from __future__ import annotations

import ast
import inspect
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from data_api.app import Deps, create_app
from data_api.schemas import SchemaCache
from rapps.common import actions
from rapps.common.client import DataApiClient
from rapps.sleeping_cell.app import replay
from sim.tools.schema_registry import Manifest

from .conftest import REPO_ROOT

RAPPS = REPO_ROOT / "rapps"
ALLOWED_SIM = {"sim.output.kafka", "sim.tools.schema_registry"}
FORBIDDEN_TOP = {"clickhouse_connect", "redis", "data_api", "scoring", "sqlalchemy", "psycopg"}


def rapp_files() -> list[Path]:
    files = sorted(RAPPS.rglob("*.py"))
    assert files
    return files


def test_client_has_no_faults_method() -> None:
    names = [n for n, _ in inspect.getmembers(DataApiClient)]
    assert not [n for n in names if "fault" in n.lower() or "label" in n.lower()]
    src = inspect.getsource(DataApiClient)
    assert "/v1/faults" not in src and "/v1/pm" in src


def code_strings(tree: ast.AST) -> list[str]:
    """String constants of the code, docstrings excluded."""
    docs = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = n.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docs.add(id(body[0].value))
    return [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs
    ]


def test_client_refuses_paths_outside_the_rapp_allowlist() -> None:
    import pytest

    client = DataApiClient(
        http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    )
    for path in ("/v1/" + "faults", "/v1/subscriptions", "/healthz"):
        with pytest.raises(ValueError):
            client._get(path)


def test_client_reads_relations_and_the_allowlist_still_blocks_faults() -> None:
    from rapps.common.client import ALLOWED_PREFIXES

    assert "/v1/relations" in ALLOWED_PREFIXES
    assert not [p for p in ALLOWED_PREFIXES if "fault" in p]
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"items": [{"meas_obj_ldn": "x"}], "next_page_token": None})

    client = DataApiClient(
        http=httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))
    )
    t0 = datetime(2026, 1, 5, 8, tzinfo=UTC)
    items = list(client.relations("r1", t0, t0 + timedelta(hours=1), target_cell_id="c002"))
    assert items == [{"meas_obj_ldn": "x"}]
    assert seen[0].url.path == "/v1/relations"
    q = dict(seen[0].url.params)
    assert q["target_cell_id"] == "c002" and q["granularity"] == "1m" and "cell_id" not in q


def test_no_rapp_names_the_faults_endpoint_or_labels() -> None:
    for f in rapp_files():
        offending = [
            s
            for s in code_strings(ast.parse(f.read_text(encoding="utf-8")))
            if "faults" in s or "label" in s.lower()
        ]
        assert not offending, f"{f.relative_to(REPO_ROOT)}: {offending}"


def test_rapps_import_no_data_store_or_simulator_internals() -> None:
    for f in rapp_files():
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for m in mods:
                top = m.split(".")[0]
                rel = f.relative_to(REPO_ROOT)
                assert top not in FORBIDDEN_TOP, f"{rel} imports {m}"
                if top == "sim":
                    assert m in ALLOWED_SIM, f"{rel} imports {m}"


# -- a full replay through the data API ---------------------------------------------------
T0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
CELLS = ["gnb1001-c001", "gnb1001-c002", "gnb1001-c003"]
SILENT = range(30, 50)  # c001 silent at minutes 30-49 of the 2 hours


def du_dn(c: str) -> str:
    return f"ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU={c[-1]}"


def cu_dn(c: str) -> str:
    return f"ManagedElement=gnb1001,GNBCUCPFunction=1,NRCellCU={c[-1]}"


class ReplayStore:
    """Two hours of three cells, served as the data API's store would."""

    def __init__(self) -> None:
        self.rows = []
        for m in range(120):
            t = T0 + timedelta(minutes=m)
            for c in CELLS:
                quiet = c == CELLS[0] and m in SILENT
                du = {"CellAvailNRCellDU": 100.0, "DRB.MeanActiveUeDl": 0.0 if quiet else 2.0}
                cu = {
                    "RRC.ConnEstabAtt": 0.0 if quiet else 3.0,
                    "MM.HoExeIntraReq": 4.0,
                    "MM.HoExeIntraSucc": 3.0,
                    "MM.HoExeInterReq": 0.0,
                    "MM.HoExeInterSucc": 0.0,
                }
                for cls, dn, counters in (("NRCellDU", du_dn(c), du), ("NRCellCU", cu_dn(c), cu)):
                    self.rows.append(
                        {
                            "begin_time": t,
                            "granularity_sec": 60,
                            "run_id": "r",
                            "seed": 1,
                            "gnb_id": 1001,
                            "cell_id": c,
                            "persona": "business",
                            "suspect": 0,
                            "meas_obj_class": cls,
                            "meas_obj_ldn": dn,
                            "counters": counters,
                            "dists": {},
                            "vendor_ext": {},
                        }
                    )
        self.rows.sort(key=lambda r: (r["begin_time"], r["meas_obj_ldn"]))

    def run(self, run_id):
        return {"run_id": run_id} if run_id == "r" else None

    def runs(self, limit, after):
        return [{"run_id": "r", "status": "completed", "start_utc": T0, "days": 1}]

    def topology(self, run_id, cls, gnb_id, cell_id, limit, after):
        out = []
        for c in CELLS:
            dn = du_dn(c) if cls == "NRCellDU" else cu_dn(c)
            out.append({"dn": dn, "meas_obj_class": cls, "gnb_id": 1001, "cell_id": c,
                        "neighbour_cell_ids": [n for n in CELLS if n != c],
                        "timezone": "America/Los_Angeles"})  # fmt: skip
        return out

    def pm(self, run_id, start, end, cls, gnb_id, cell_id, dn, names, limit, after):
        rows = [r for r in self.rows if start <= r["begin_time"] < end]
        if after:
            key = (datetime.fromisoformat(after[0]).replace(tzinfo=UTC), after[1])
            rows = [r for r in rows if (r["begin_time"], r["meas_obj_ldn"]) > key]
        return rows[: limit + 1]


def test_replay_reads_only_runs_topology_and_pm() -> None:
    manifest = Manifest.load(REPO_ROOT / "schemas/registry.json")
    deps = Deps(ReplayStore(), None, SchemaCache(manifest, None), manifest, None)
    paths: list[str] = []
    bodies: list[Any] = []

    def record(resp: httpx.Response) -> None:
        paths.append(resp.request.url.path)
        resp.read()
        if resp.request.url.path == "/v1/pm":
            bodies.extend(json.loads(resp.content)["items"])

    with TestClient(create_app(lambda: deps)) as http:
        http.event_hooks["response"].append(record)
        sink = actions.ListSink()
        s = replay(
            DataApiClient(http=http),
            "r",
            sink,
            end=T0 + timedelta(hours=2),
            clock=lambda: "2026-12-22T00:00:00.000Z",
        )
    assert set(paths) == {"/v1/runs", "/v1/topology", "/v1/pm"}
    assert paths.count("/v1/pm") == 2  # one query per hour
    assert bodies and all("active_faults" not in r for r in bodies)
    got = [
        (r["action_type"], r["cell_id"], r["episode_start"], r["data_time"]) for r in sink.records
    ]
    assert got == [
        ("sleeping_cell.detected", "gnb1001-c001", "2026-01-05T08:30:00Z", "2026-01-05T08:34:00Z"),
        ("sleeping_cell.cleared", "gnb1001-c001", "2026-01-05T08:30:00Z", "2026-01-05T08:51:00Z"),
    ]
    assert s.detected == {"suspected": 1, "confirmed": 0} and s.cleared == 1 and s.minutes == 120
    assert sink.records[0]["target_dn"] == du_dn(CELLS[0])
