"""Data API (data_api/): parameters, pagination, RFC 7807 errors, label removal, catalogue.

ClickHouse and Redis are faked here; tests/integration/test_data_api_store.py runs the real
queries against ClickHouse.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from data_api import paging
from data_api.app import Deps, create_app
from data_api.latest import LatestReader
from data_api.schemas import SchemaCache
from data_api.store import Store
from sim.tools.schema_registry import Manifest, RegistryError

from .conftest import REPO_ROOT

T0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
RUN = "r1"
CATALOG = [
    {"id": "rrc_setup_sr", "level": "cell", "status": "available"},
    {"id": "dl_prb_util", "level": "cell", "status": "available"},
    {"id": "data_energy_efficiency", "level": "gnb", "status": "available"},
    {"id": "relation_ho_success_rate", "level": "relation", "status": "available"},
]


def pm_row(minute: int, ldn: str) -> dict[str, Any]:
    return {
        "begin_time": T0 + timedelta(minutes=minute),
        "granularity_sec": 60,
        "run_id": RUN,
        "seed": 42,
        "gnb_id": 1001,
        "meas_obj_class": "NRCellDU",
        "meas_obj_ldn": ldn,
        "cell_id": ldn[-4:],
        "persona": "business",
        "suspect": 0,
        "counters": {"CellAvailNRCellDU": 100.0},
        "dists": {"RRU.PrbTotDlDist": [1, 2]},
        "vendor_ext": {"VS.SinrAvgDb": 12.5},
    }


def rel_row(minute: int, ldn: str) -> dict[str, Any]:
    return {
        "begin_time": T0 + timedelta(minutes=minute),
        "granularity_sec": 60,
        "rops": 1,
        "run_id": RUN,
        "gnb_id": 1001,
        "cell_id": "c001",
        "persona": "business",
        "suspect": 0,
        "cell_ldn": "dn-c001",
        "meas_obj_ldn": ldn,
        "target_cell_id": "c002",
        "target_ldn": "dn-c002",
        "counters": {"MM.HoExeIntraReq": 4.0, "MM.HoExeIntraSucc": 3.0},
    }


class FakeStore:
    """In-memory Store: same method signatures, keyset semantics of the real queries."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.pm_rows = [pm_row(m, f"dn-c{c:03d}") for m in range(3) for c in range(1, 5)]

    def run(self, run_id: str):
        return {"run_id": RUN} if run_id == RUN else None

    def runs(self, limit, after):
        rows = [{"run_id": r, "event_time": T0} for r in ("a", "b", "c")]
        rows = [r for r in rows if not after or r["run_id"] > after[0]]
        return rows[: limit + 1]

    def topology(self, run_id, cls, gnb_id, cell_id, limit, after):
        return []

    def cell_dns(self, run_id, cell_id):
        return ("du-dn", "cu-dn") if cell_id == "c001" else None

    def pm(self, run_id, start, end, cls, gnb_id, cell_id, dn, names, limit, after):
        self.calls.append(("pm", (start, end, names, after)))
        key = lambda r: (paging.ch_time(r["begin_time"]), r["meas_obj_ldn"])  # noqa: E731
        rows = sorted(self.pm_rows, key=key)
        rows = [r for r in rows if start <= r["begin_time"] < end]
        if after:
            rows = [r for r in rows if key(r) > tuple(after)]
        return rows[: limit + 1]

    def relations(self, g, run_id, start, end, gnb_id, cell_id, target, dn, names, limit, after):
        self.calls.append(("relations", (g, start, end, cell_id, target, names, after)))
        rows = [rel_row(m, f"dn-c{c:03d},NRCellRelation={c + 1}") for m in range(2) for c in (1, 2)]
        key = lambda r: (paging.ch_time(r["begin_time"]), r["meas_obj_ldn"])  # noqa: E731
        rows = sorted(rows, key=key)
        if after:
            rows = [r for r in rows if key(r) > tuple(after)]
        return rows[: limit + 1]

    def last_closed(self, run_id, minutes):
        return (T0, T0 + timedelta(minutes=minutes))

    def kpi_catalog(self):
        return CATALOG

    def kpi(self, level, g, run_id, start, end, kpis, gnb_id, cell_dns, limit, after, **rel):
        self.calls.append(("kpi", (level, g, start, end, tuple(kpis), cell_dns, after, rel)))
        return [{"bucket_start": start, "cell_id": "c001", "gnb_id": 1001, "rrc_setup_sr": 99.5}]

    def faults(self, run_id, start, end, fault_type, gnb_id, dn, limit, after):
        return [{"fault_id": "f1", "start_time": T0, "end_time": None}]

    def actions(self, run_id, start, end, rapp_id, rapp_version, record_type, action_type, dn,
                limit, after):  # fmt: skip
        self.calls.append(("actions", (rapp_id, rapp_version, record_type, action_type, dn, after)))
        key = lambda r: (paging.ch_time(r["data_time"]), r["action_id"], r["record_type"])  # noqa: E731
        rows = sorted(self.action_rows, key=key)
        if after:
            rows = [r for r in rows if key(r) > tuple(after)]
        return rows[: limit + 1]

    action_rows = [
        {
            "record_type": "alert",
            "action_id": f"a{i}",
            "action_type": "sleeping_cell.detected",
            "run_id": RUN,
            "rapp_id": "sleeping-cell",
            "rapp_version": "0.2.0",
            "producer": "rapp",
            "target_dn": "dn-c001",
            "cell_id": "c001",
            "gnb_id": 1001,
            "episode_id": "e1",
            "data_time": T0 + timedelta(minutes=i),
            "published_at": T0 + timedelta(minutes=i, seconds=1),
            "episode_start": T0,
            "confidence": "suspected",
            "evidence": '{"silent_minutes": 5}',
            "recommended_action": "",
            # columns of the other record types are empty in the table
            "status": "",
            "effective_rop": None,
            "reject_reason": "",
            "reason": "",
        }
        for i in range(3)
    ]


class FakeRedis:
    def __init__(self, recs: list[dict]) -> None:
        self.data = {f"pm:latest:{r['meas_obj_ldn']}": json.dumps(r) for r in recs}

    def scan_iter(self, match: str, count: int):
        prefix = match.rstrip("*")
        return [k for k in self.data if k.startswith(prefix)]

    def mget(self, keys):
        return [self.data.get(k) for k in keys]


MANIFEST = Manifest.load(REPO_ROOT / "schemas/registry.json")


def make_client(store=None, latest=None, fetch=None, evaluation=True) -> TestClient:
    deps = Deps(
        store=store or FakeStore(),
        latest=latest,
        schemas=SchemaCache(MANIFEST, fetch),
        manifest=MANIFEST,
        bootstrap_servers="kafka:9092",
        evaluation=evaluation,
    )
    return TestClient(create_app(lambda: deps))


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def client(store):
    with make_client(store) as c:
        yield c


PM = {"run_id": RUN, "from": "2026-01-05T08:00:00Z", "to": "2026-01-05T09:00:00Z"}


def assert_problem(resp, status: int, code: str) -> dict:
    assert resp.status_code == status, resp.text
    assert resp.headers["content-type"] == "application/problem+json"
    body = resp.json()
    assert body["type"] == f"urn:gnb-kpi-sim:problem:{code}"
    assert body["status"] == status and body["title"]
    return body


# -- pagination ----------------------------------------------------------------------------
def test_pm_pages_cover_every_row_once_in_order(client, store) -> None:
    seen, token, pages = [], None, 0
    while True:
        params = {**PM, "limit": 5} | ({"page_token": token} if token else {})
        body = client.get("/v1/pm", params=params).json()
        seen += [(r["begin_time"], r["meas_obj_ldn"]) for r in body["items"]]
        pages += 1
        token = body["next_page_token"]
        if token is None:
            break
    assert pages == 3  # 12 rows, 5 a page
    assert seen == sorted(seen) and len(seen) == len(set(seen)) == 12


def test_exact_multiple_of_limit_has_no_empty_last_page(client) -> None:
    body = client.get("/v1/pm", params={**PM, "limit": 12}).json()
    assert len(body["items"]) == 12 and body["next_page_token"] is None


def test_page_token_only_continues_its_own_query(client) -> None:
    token = client.get("/v1/pm", params={**PM, "limit": 5}).json()["next_page_token"]
    other = {**PM, "to": "2026-01-05T08:30:00Z", "limit": 5, "page_token": token}
    assert_problem(client.get("/v1/pm", params=other), 400, "invalid-page-token")
    # limit may change between pages
    ok = client.get("/v1/pm", params={**PM, "limit": 7, "page_token": token})
    assert ok.status_code == 200 and len(ok.json()["items"]) == 7


@pytest.mark.parametrize("token", ["garbage!", "eyJ2IjoxfQ", paging.encode_token({}, [1])])
def test_malformed_page_token_is_400(client, token) -> None:
    resp = client.get("/v1/pm", params={**PM, "page_token": token})
    assert_problem(resp, 400, "invalid-page-token")


@pytest.mark.parametrize("limit", [0, 10_001])
def test_limit_is_1_to_10000(client, limit) -> None:
    body = assert_problem(
        client.get("/v1/pm", params={**PM, "limit": limit}), 400, "invalid-parameter"
    )
    assert body["invalid_params"][0]["name"] == "limit"


def test_runs_pages(client) -> None:
    first = client.get("/v1/runs", params={"limit": 2}).json()
    assert [r["run_id"] for r in first["items"]] == ["a", "b"]
    assert first["items"][0]["event_time"] == "2026-01-05T08:00:00Z"
    rest = client.get("/v1/runs", params={"page_token": first["next_page_token"]}).json()
    assert [r["run_id"] for r in rest["items"]] == ["c"] and rest["next_page_token"] is None


# -- windows and parameters ----------------------------------------------------------------
def test_window_of_31_days_is_allowed_and_32_is_not(client) -> None:
    ok = {**PM, "to": "2026-02-05T08:00:00Z"}
    assert client.get("/v1/pm", params=ok).status_code == 200
    too = {**PM, "to": "2026-02-05T08:00:01Z"}
    assert_problem(client.get("/v1/pm", params=too), 400, "window-too-large")


@pytest.mark.parametrize(
    "change, code",
    [
        ({"to": "2026-01-05T08:00:00Z"}, "invalid-window"),
        ({"from": "2026-01-05T08:00:00"}, "invalid-time"),  # no zone
        ({"from": "yesterday"}, "invalid-parameter"),
        ({"run_id": "bad id;"}, "invalid-parameter"),
        ({"meas_obj_class": "NRCellXX"}, "invalid-parameter"),
    ],
)
def test_bad_pm_parameters_are_400(client, change, code) -> None:
    assert_problem(client.get("/v1/pm", params={**PM, **change}), 400, code)


def test_times_are_converted_to_utc(client, store) -> None:
    resp = client.get("/v1/pm", params={**PM, "from": "2026-01-05T00:00:00-08:00"})
    assert resp.status_code == 200
    start, _end, _names, _after = store.calls[-1][1]
    assert start == T0


def test_unknown_run_is_404(client) -> None:
    for path, extra in [
        ("/v1/pm", PM),
        ("/v1/topology", {}),
        ("/v1/kpi", {"latest": "true"}),
        ("/v1/faults", PM),
        ("/v1/pm/latest", {}),
    ]:
        resp = client.get(path, params={**extra, "run_id": "nope"})
        assert_problem(resp, 404, "unknown-run")


def test_unknown_path_is_a_problem_too(client) -> None:
    assert_problem(client.get("/v1/nothing"), 404, "not-found")


def test_measurement_names_are_passed_as_a_list(client, store) -> None:
    client.get("/v1/pm", params={**PM, "measurements": "RRC.ConnEstabAtt, DRB.MeanActiveUeDl,"})
    assert store.calls[-1][1][2] == ["RRC.ConnEstabAtt", "DRB.MeanActiveUeDl"]


# -- PM record shape and labels ------------------------------------------------------------
def test_pm_items_have_the_record_shape_without_labels(client) -> None:
    rec = client.get("/v1/pm", params={**PM, "limit": 1}).json()["items"][0]
    assert rec["begin_time"] == "2026-01-05T08:00:00Z"
    assert rec["end_time"] == "2026-01-05T08:01:00Z"
    assert rec["measurements"] == {"CellAvailNRCellDU": 100.0, "RRU.PrbTotDlDist": [1, 2]}
    assert rec["vendor_ext"] == {"VS.SinrAvgDb": 12.5}
    assert rec["suspect"] is False
    assert "active_faults" not in rec
    schema = json.loads((REPO_ROOT / "schemas/pm-record.schema.json").read_text())
    assert set(rec) <= set(schema["properties"])


def test_pm_latest_strips_labels_and_filters() -> None:
    recs = [
        {**pm_row(0, "dn-a"), "begin_time": "x", "active_faults": ["f1"]},
        {**pm_row(0, "dn-b"), "begin_time": "x", "active_faults": [], "run_id": "other"},
        {**pm_row(0, "dn-c"), "begin_time": "x", "meas_obj_class": "NRCellCU"},
    ]
    reader = LatestReader(FakeRedis(recs), "pm:latest:{meas_obj_ldn}")
    with make_client(latest=reader) as c:
        items = c.get("/v1/pm/latest", params={"run_id": RUN}).json()["items"]
        assert [r["meas_obj_ldn"] for r in items] == ["dn-a", "dn-c"]
        assert all("active_faults" not in r for r in items)
        du = c.get("/v1/pm/latest", params={"run_id": RUN, "meas_obj_class": "NRCellDU"})
        assert [r["meas_obj_ldn"] for r in du.json()["items"]] == ["dn-a"]
        one = c.get("/v1/pm/latest", params={"run_id": RUN, "dn": "dn-c"}).json()["items"]
        assert [r["meas_obj_ldn"] for r in one] == ["dn-c"]
        assert c.get("/v1/pm/latest", params={"run_id": RUN, "dn": "zz"}).json()["items"] == []


def test_pm_latest_without_redis_is_503(client) -> None:
    assert_problem(client.get("/v1/pm/latest", params={"run_id": RUN}), 503, "redis-unavailable")


# -- KPIs ----------------------------------------------------------------------------------
def test_kpi_latest_uses_the_last_closed_period(client, store) -> None:
    body = client.get("/v1/kpi", params={"run_id": RUN, "latest": "true"}).json()
    assert body["window"] == {"from": "2026-01-05T08:00:00Z", "to": "2026-01-05T08:15:00Z"}
    assert body["kpis"] == ["rrc_setup_sr", "dl_prb_util"]
    hour = client.get("/v1/kpi", params={"run_id": RUN, "latest": "true", "granularity": "1h"})
    assert hour.json()["window"]["to"] == "2026-01-05T09:00:00Z"


@pytest.mark.parametrize(
    "params, status, code",
    [
        ({"latest": "true", "from": "2026-01-05T08:00:00Z"}, 400, "invalid-window"),
        ({}, 400, "invalid-window"),
        ({"latest": "true", "kpis": "data_energy_efficiency"}, 400, "unknown-kpi"),
        ({"latest": "true", "kpis": "rrc_setup_sr;DROP TABLE x"}, 400, "unknown-kpi"),
        ({"latest": "true", "level": "gnb", "cell_id": "c001"}, 400, "invalid-parameter"),
        ({"latest": "true", "target_cell_id": "c002"}, 400, "invalid-parameter"),
        ({"latest": "true", "level": "relation", "kpis": "rrc_setup_sr"}, 400, "unknown-kpi"),
        ({"latest": "true", "cell_id": "c999"}, 404, "unknown-cell"),
        ({"latest": "true", "granularity": "5m"}, 400, "invalid-parameter"),
    ],
)
def test_bad_kpi_requests(client, params, status, code) -> None:
    assert_problem(client.get("/v1/kpi", params={"run_id": RUN, **params}), status, code)


def test_kpi_one_cell_uses_its_du_and_cu_dns(client, store) -> None:
    params = {**PM, "cell_id": "c001", "kpis": "rrc_setup_sr", "granularity": "1h"}
    body = client.get("/v1/kpi", params=params).json()
    assert body["items"] == [
        {
            "bucket_start": "2026-01-05T08:00:00Z",
            "cell_id": "c001",
            "gnb_id": 1001,
            "rrc_setup_sr": 99.5,
        }
    ]
    level, g, _s, _e, kpis, dns, _after, _rel = store.calls[-1][1]
    assert (level, g, kpis, dns) == ("cell", "1h", ("rrc_setup_sr",), ("du-dn", "cu-dn"))


def test_relation_level_kpis_filter_source_and_target(client, store) -> None:
    params = {**PM, "level": "relation", "cell_id": "c001", "target_cell_id": "c002"}
    body = client.get("/v1/kpi", params=params).json()
    assert body["level"] == "relation" and body["kpis"] == ["relation_ho_success_rate"]
    level, _g, _s, _e, _k, dns, _a, rel = store.calls[-1][1]
    assert (level, dns) == ("relation", None)  # no cell DN lookup: cell_id is the source cell
    assert rel == {"cell_id": "c001", "target_cell_id": "c002"}


def test_relations_page_and_have_the_relation_shape(client, store) -> None:
    seen, token = [], None
    while True:
        params = {**PM, "limit": 3, "target_cell_id": "c002"} | (
            {"page_token": token} if token else {}
        )
        body = client.get("/v1/relations", params=params).json()
        seen += body["items"]
        token = body["next_page_token"]
        if token is None:
            break
    assert len(seen) == 4
    keys = [(r["begin_time"], r["meas_obj_ldn"]) for r in seen]
    assert keys == sorted(keys) and len(set(keys)) == 4
    rec = seen[0]
    assert rec == {
        "begin_time": "2026-01-05T08:00:00Z",
        "end_time": "2026-01-05T08:01:00Z",
        "granularity_sec": 60,
        "rops": 1,
        "run_id": RUN,
        "gnb_id": 1001,
        "meas_obj_class": "NRCellRelation",
        "meas_obj_ldn": "dn-c001,NRCellRelation=2",
        "cell_id": "c001",
        "cell_ldn": "dn-c001",
        "target_cell_id": "c002",
        "target_ldn": "dn-c002",
        "persona": "business",
        "suspect": False,
        "measurements": {"MM.HoExeIntraReq": 4.0, "MM.HoExeIntraSucc": 3.0},
    }
    g, _s, _e, cell, target, names, _after = store.calls[-1][1]
    assert (g, cell, target, names) == ("1m", None, "c002", None)


def test_relations_parameters(client, store) -> None:
    client.get(
        "/v1/relations", params={**PM, "granularity": "15m", "measurements": "MM.HoExeIntraReq"}
    )
    g, *_rest, names, _after = store.calls[-1][1]
    assert (g, names) == ("15m", ["MM.HoExeIntraReq"])
    assert_problem(
        client.get("/v1/relations", params={**PM, "granularity": "5m"}), 400, "invalid-parameter"
    )
    assert_problem(client.get("/v1/relations", params={**PM, "run_id": "nope"}), 404, "unknown-run")


def test_pm_nrcellcu_records_carry_their_relations(store) -> None:
    store.pm_rows = [
        {
            **pm_row(0, "dn-c001"),
            "meas_obj_class": "NRCellCU",
            "rel_ldn": ["dn-c001,NRCellRelation=2"],
            "rel_counters": [{"MM.HoExeIntraReq": 4.0, "MM.HoExeIntraSucc": 3.0}],
        }
    ]
    with make_client(store) as c:
        rec = c.get("/v1/pm", params=PM).json()["items"][0]
    assert rec["relations"] == [
        {
            "meas_obj_ldn": "dn-c001,NRCellRelation=2",
            "measurements": {"MM.HoExeIntraReq": 4.0, "MM.HoExeIntraSucc": 3.0},
        }
    ]


def test_gnb_level_kpis(client, store) -> None:
    params = {**PM, "level": "gnb"}
    assert client.get("/v1/kpi", params=params).json()["kpis"] == ["data_energy_efficiency"]


# -- faults, catalogue, schemas ------------------------------------------------------------
def test_faults_are_served_for_evaluation(client) -> None:
    body = client.get("/v1/faults", params=PM).json()
    assert body["items"] == [
        {"fault_id": "f1", "start_time": "2026-01-05T08:00:00Z", "end_time": None}
    ]


def test_actions_page_and_have_the_fields_of_their_record_type(client, store) -> None:
    params = {**PM, "rapp_id": "sleeping-cell", "record_type": "alert", "limit": 2}
    first = client.get("/v1/actions", params=params).json()
    assert [a["action_id"] for a in first["items"]] == ["a0", "a1"]
    second = client.get(
        "/v1/actions", params={**params, "page_token": first["next_page_token"]}
    ).json()
    assert [a["action_id"] for a in second["items"]] == ["a2"]
    assert second["next_page_token"] is None
    a = first["items"][0]
    assert a["evidence"] == {"silent_minutes": 5}
    assert a["recommended_action"] is None
    assert a["data_time"] == "2026-01-05T08:00:00Z"
    assert not {"status", "effective_rop", "reject_reason", "reason"} & set(a)
    assert store.calls[0] == ("actions", ("sleeping-cell", None, "alert", None, None, None))
    assert_problem(
        client.get("/v1/actions", params={**PM, "record_type": "nope"}), 400, "invalid-parameter"
    )


def test_actions_are_served_without_evaluation() -> None:
    with make_client(evaluation=False) as c:
        assert c.get("/v1/actions", params=PM).status_code == 200


def test_datatypes_catalogue(client) -> None:
    items = {d["id"]: d for d in client.get("/v1/datatypes").json()["items"]}
    assert set(items) == {"pm", "relation", "kpi", "topology", "run", "fault", "action"}
    assert items["relation"]["endpoints"] == ["/v1/relations"]
    assert items["relation"]["schema"] is None and items["relation"]["delivery"] is None
    assert items["pm"]["schema"] == {
        "group": "gnb-kpi-sim",
        "artifact": "ran.pm.v1-value",
        "version": MANIFEST.artifacts["pm"].version,
        "href": "/v1/datatypes/pm/schema",
    }
    assert items["fault"]["evaluation_only"] is True
    assert [k for k, d in items.items() if d["evaluation_only"]] == ["fault"]
    assert items["kpi"]["schema"] is None
    kpi = client.get("/v1/datatypes/kpi").json()
    assert [k["id"] for k in kpi["kpis"]] == [k["id"] for k in CATALOG]
    assert_problem(client.get("/v1/datatypes/nope"), 404, "unknown-datatype")


def test_subscriptions_list_the_topics(client) -> None:
    body = client.get("/v1/subscriptions").json()
    assert body["bootstrap_servers"] == "kafka:9092"
    topics = {s["datatype"]: s["kafka_topic"] for s in body["items"]}
    assert topics == {
        "pm": "ran.pm.v1",
        "topology": "ran.topology.v1",
        "run": "sim.run.v1",
        "fault": "ran.event.v1",
        "action": "rapp.action.v1",
    }


def test_schema_is_read_once_at_the_pinned_version() -> None:
    calls = []

    def fetch(group, artifact, version):
        calls.append((group, artifact, version))
        return (REPO_ROOT / "schemas/pm-record.schema.json").read_text()

    with make_client(fetch=fetch) as c:
        for _ in range(3):
            body = c.get("/v1/datatypes/pm/schema").json()
        assert body["title"] or body["$id"]
        assert calls == [("gnb-kpi-sim", "ran.pm.v1-value", MANIFEST.artifacts["pm"].version)]
        assert_problem(c.get("/v1/datatypes/kpi/schema"), 404, "no-schema")


def test_schema_registry_down_is_503() -> None:
    def fetch(*_):
        raise RegistryError("unreachable")

    with make_client(fetch=fetch) as c:
        assert_problem(c.get("/v1/datatypes/pm/schema"), 503, "schema-registry-unavailable")


# -- SQL is built from bound parameters only -----------------------------------------------
def test_store_never_puts_values_into_sql() -> None:
    seen: list[tuple[str, dict]] = []

    def query(sql, params):
        seen.append((sql, params))
        return [{"n": 1, "t": T0}] if "count()" in sql else []

    evil = "x' OR 1=1 --"
    s = Store(query, "gnb_it")
    end = T0 + timedelta(hours=1)
    s.runs(10, [evil])
    s.run(evil)
    s.topology(evil, "NRCellDU", 1, evil, 10, [evil, evil])
    s.cell_dns(evil, evil)
    s.pm(evil, T0, end, "NRCellDU", 1, evil, evil, [evil], 10, ["2026-01-05 08:00:00", evil])
    s.last_closed(evil, 15)
    s.kpi(
        "cell",
        "15m",
        evil,
        T0,
        end,
        ["rrc_setup_sr"],
        1,
        (evil, evil),
        10,
        ["2026-01-05 08:00:00", evil],
    )
    s.kpi("gnb", "1h", evil, T0, end, ["data_energy_efficiency"], 1, None, 10, None)
    s.faults(evil, T0, end, evil, 1, evil, 10, ["2026-01-05 08:00:00", evil])
    s.actions(evil, T0, end, evil, evil, evil, evil, evil, 10, ["2026-01-05 08:00:00", evil, evil])
    for sql, _params in seen:
        assert evil not in sql and "OR 1=1" not in sql
        assert "gnb_it." in sql
        assert "active_faults" not in sql
    assert all(evil in json.dumps(p, default=str) for _, p in seen)  # it went in as a value


def test_store_rejects_bad_identifiers() -> None:
    with pytest.raises(ValueError):
        Store(lambda *_: [], "default; DROP TABLE x")
    s = Store(lambda *_: [], "default")
    with pytest.raises(ValueError):
        s.kpi("cell", "15m", RUN, T0, T0, ["a b"], None, None, 10, None)


def test_last_closed_period() -> None:
    def at(last: datetime):
        return Store(lambda *_: [{"n": 1, "t": last}]).last_closed(RUN, 15)

    # 08:14 is the last minute of 08:00-08:15: that period is closed
    assert at(T0 + timedelta(minutes=14)) == (T0, T0 + timedelta(minutes=15))
    assert at(T0 + timedelta(minutes=13)) == (T0 - timedelta(minutes=15), T0)
    assert Store(lambda *_: [{"n": 0, "t": T0}]).last_closed(RUN, 15) is None


def test_naive_times_are_utc_whatever_the_local_zone(monkeypatch) -> None:
    import time

    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        naive = datetime(2026, 1, 6, 2, 1)  # as clickhouse-connect returns a UTC column
        assert paging.ch_time(naive) == "2026-01-06 02:01:00"
        assert paging.iso(naive) == "2026-01-06T02:01:00Z"
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_evaluation_can_be_turned_off() -> None:
    with make_client(evaluation=False) as c:
        assert_problem(c.get("/v1/faults", params=PM), 404, "evaluation-disabled")
        assert "fault" not in {d["id"] for d in c.get("/v1/datatypes").json()["items"]}
        assert_problem(c.get("/v1/datatypes/fault"), 404, "unknown-datatype")
        topics = {s["kafka_topic"] for s in c.get("/v1/subscriptions").json()["items"]}
        assert "ran.event.v1" not in topics and "ran.pm.v1" in topics


def test_evaluation_setting_from_env(monkeypatch) -> None:
    import data_api.app as mod

    seen = {}

    class Stop(Exception):
        pass

    def fake_deps(*args):
        seen["evaluation"] = args[-1]
        raise Stop

    monkeypatch.setattr(mod, "Deps", fake_deps)
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kw: object())
    for value, expected in [(None, True), ("true", True), ("false", False), ("0", False)]:
        if value is None:
            monkeypatch.delenv("DATA_API_EVALUATION", raising=False)
        else:
            monkeypatch.setenv("DATA_API_EVALUATION", value)
        with pytest.raises(Stop):
            mod.build_from_env()
        assert seen["evaluation"] is expected, value
