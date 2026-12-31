"""Data API against a real ClickHouse: the store's SQL (bound parameters, parameterized views,
keyset tuples, FINAL) through the app, on 30 minutes of a run with a sleeping-cell fault.

Run minutes 1080-1109 (local 18:00-18:30 = 02:00-02:30 UTC on 2026-01-06) of all 306 objects,
the run's topology, its sim_runs row and its fault labels.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from itertools import islice
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi.testclient import TestClient

from data_api.app import Deps, create_app
from data_api.schemas import SchemaCache
from data_api.store import Store, clickhouse_query
from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.labels import LabelTracker
from sim.output.topology import topology_records
from sim.pipeline import DayPipeline
from sim.tools.schema_registry import Manifest
from sim.topology import build_topology

from ..conftest import REPO_ROOT
from .conftest import DB

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.skipif(not os.environ.get("CH_IT_HOST"), reason="CH_IT_HOST not set"),
]
RUN = "it-api"
FIRST, LAST = 1080, 1110  # run minutes [FIRST, LAST)
SLEEPER = "gnb1003-c010"
WINDOW = {"run_id": RUN, "from": "2026-01-06T02:00:00Z", "to": "2026-01-06T02:30:00Z"}
FAULTS = [
    {"fault_id": "f-sleep", "type": "sleeping_cell", "cell_id": SLEEPER,
     "start": "2026-01-05T18:00:00", "duration_min": 60},
]  # fmt: skip


@pytest.fixture(scope="module")
def run():
    raw = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
    for spec in raw["faults"]["random"].values():
        for k in [k for k in spec if k.startswith("rate_per_")]:
            spec[k] = 0
    raw["faults"]["scheduled"] = FAULTS
    scn = parse_scenario(raw)
    topo = build_topology(scn)
    pipe = DayPipeline(scn, topo)
    day = pipe.day(0)
    it = RecordBuilder(scn, topo, RUN).day(day.traffic, day.results, day.gnbs, day.faults)
    rops = list(islice(it, FIRST, LAST))
    tracker = LabelTracker(RUN, topo, pipe.start_utc)
    tracker.add_day(day)
    labels = [lab for m in range(LAST) for lab in tracker.at(m)]
    topo_recs = topology_records(scn, topo, RUN, "hash", "2026-01-05T08:00:00.000Z")
    return rops, labels, topo_recs


def insert(ch, table: str, records: list[dict]) -> None:
    rows = [[json.dumps(r, separators=(",", ":"))] for r in records]
    ch.insert(f"{DB}.{table}", rows, column_names=["raw"])


@pytest.fixture(scope="module")
def loaded(ch, run):
    rops, labels, topo_recs = run
    insert(ch, "pm_ingest", [r for rop in rops for r in rop])
    insert(ch, "ran_events_ingest", labels)
    insert(ch, "topology_ingest", topo_recs)
    t0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    ch.insert(
        f"{DB}.sim_runs",
        [[RUN, "started", 42, "hash", "2", "scenario-1", "accelerated", "max", t0, 1, 0, 0, t0]],
        column_names=[
            "run_id", "status", "seed", "config_hash", "schema_version", "scenario_id", "mode",
            "speed", "start_utc", "days", "rops", "rows", "event_time",
        ],
    )  # fmt: skip
    return run


@pytest.fixture(scope="module")
def api(ch, loaded):
    manifest = Manifest.load(REPO_ROOT / "schemas/registry.json")
    deps = Deps(Store(clickhouse_query(ch), DB), None, SchemaCache(manifest, None), manifest, None)
    with TestClient(create_app(lambda: deps)) as c:
        yield c


def all_pages(api, path: str, params: dict) -> tuple[list[dict], int]:
    items, token, pages = [], None, 0
    while True:
        p = {**params, **({"page_token": token} if token else {})}
        resp = api.get(path, params=p)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        items += body["items"]
        pages += 1
        if (token := body["next_page_token"]) is None:
            return items, pages


def test_pm_pages_return_every_record_once_in_order(api, loaded) -> None:
    rops = loaded[0]
    items, pages = all_pages(api, "/v1/pm", {**WINDOW, "limit": 1000})
    assert pages == 10  # 30 x 306 = 9180 records
    keys = [(r["begin_time"], r["meas_obj_ldn"]) for r in items]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    expected = {(r["begin_time"][:19] + "Z", r["meas_obj_ldn"]) for rop in rops for r in rop}
    assert set(keys) == expected


def test_pm_record_matches_what_was_published_without_labels(api, loaded) -> None:
    src = next(
        r for r in loaded[0][5] if r["cell_id"] == SLEEPER and r["meas_obj_class"] == "NRCellDU"
    )
    assert src["active_faults"] == ["f-sleep"]  # labelled in the published record
    params = {**WINDOW, "dn": src["meas_obj_ldn"], "limit": 10}
    got = next(r for r in api.get("/v1/pm", params=params).json()["items"] if
               r["begin_time"] == src["begin_time"][:19] + "Z")  # fmt: skip
    assert "active_faults" not in got
    assert got["measurements"] == {
        k: v if isinstance(v, list) else float(v) for k, v in src["measurements"].items()
    }
    assert got["vendor_ext"] == {k: float(v) for k, v in src["vendor_ext"].items()}
    for k in ("run_id", "gnb_id", "cell_id", "meas_obj_class", "granularity_sec", "seed"):
        assert got[k] == src[k]


def test_pm_nrcellcu_record_carries_its_relations_as_published(api, loaded) -> None:
    src = next(
        r for r in loaded[0][7] if r["cell_id"] == SLEEPER and r["meas_obj_class"] == "NRCellCU"
    )
    assert src["relations"]
    params = {**WINDOW, "dn": src["meas_obj_ldn"], "limit": 10}
    got = next(r for r in api.get("/v1/pm", params=params).json()["items"] if
               r["begin_time"] == src["begin_time"][:19] + "Z")  # fmt: skip
    assert got["relations"] == [
        {"meas_obj_ldn": r["meas_obj_ldn"],
         "measurements": {k: float(v) for k, v in r["measurements"].items()}}
        for r in src["relations"]
    ]  # fmt: skip
    only = api.get("/v1/pm", params={**params, "measurements": "MM.HoExeIntraReq"}).json()
    assert {tuple(x["measurements"]) for r in only["items"] for x in r["relations"]} == {
        ("MM.HoExeIntraReq",)
    }
    none = api.get("/v1/pm", params={**params, "measurements": "RRC.ConnEstabAtt"}).json()
    assert all("relations" not in r for r in none["items"])


def published_relations(rops) -> dict[tuple[str, str], dict]:
    return {
        (r["begin_time"][:19] + "Z", x["meas_obj_ldn"]): x["measurements"]
        for rop in rops
        for r in rop
        for x in r.get("relations", [])
    }


def test_relations_pages_return_every_relation_minute_once(api, loaded) -> None:
    want = published_relations(loaded[0])
    items, pages = all_pages(api, "/v1/relations", {**WINDOW, "limit": 10_000})
    assert len(want) == 30 * 1190 and pages == 4
    keys = [(r["begin_time"], r["meas_obj_ldn"]) for r in items]
    assert keys == sorted(keys) and len(set(keys)) == len(keys) == len(want)
    for r in items:
        m = want[(r["begin_time"], r["meas_obj_ldn"])]
        assert r["measurements"] == {k: float(v) for k, v in m.items()}
        assert r["meas_obj_class"] == "NRCellRelation" and r["rops"] == 1
        assert r["meas_obj_ldn"].startswith(r["cell_ldn"] + ",NRCellRelation=")


def test_relations_toward_one_cell_per_15_minutes(api, loaded) -> None:
    want = published_relations(loaded[0])
    params = {**WINDOW, "granularity": "15m", "target_cell_id": SLEEPER, "limit": 1000}
    items, _ = all_pages(api, "/v1/relations", params)
    assert items and {r["target_cell_id"] for r in items} == {SLEEPER}
    assert {r["granularity_sec"] for r in items} == {900} and {r["rops"] for r in items} == {15}
    assert len(items) == 2 * len({r["meas_obj_ldn"] for r in items})
    for r in items:
        t0 = datetime.fromisoformat(r["begin_time"].replace("Z", "+00:00"))
        mins = [
            m for (t, dn), m in want.items() if dn == r["meas_obj_ldn"]
            and 0 <= (datetime.fromisoformat(t.replace("Z", "+00:00")) - t0).total_seconds() < 900
        ]  # fmt: skip
        assert len(mins) == 15
        for k in ("MM.HoExeIntraReq", "MM.HoExeIntraSucc"):
            assert r["measurements"][k] == sum(m[k] for m in mins)
    # the source-cell filter and the KPI agree with the counters
    kpi = api.get(
        "/v1/kpi",
        params={**WINDOW, "level": "relation", "target_cell_id": SLEEPER, "limit": 1000},
    ).json()
    assert kpi["kpis"] == ["relation_ho_success_rate"]
    by_key = {(r["begin_time"], r["meas_obj_ldn"]): r["measurements"] for r in items}
    assert len(kpi["items"]) == len(items)
    for k in kpi["items"]:
        m = by_key[(k["bucket_start"], k["meas_obj_ldn"])]
        req, succ = m["MM.HoExeIntraReq"], m["MM.HoExeIntraSucc"]
        assert k["target_cell_id"] == SLEEPER and k["rel_rops"] == 15
        if req:
            assert k["relation_ho_success_rate"] == pytest.approx(100 * succ / req, rel=1e-12)
        else:
            assert k["relation_ho_success_rate"] is None


def test_pm_filters(api) -> None:
    names = "RRC.ConnEstabAtt,DRB.MeanActiveUeDl,CellAvailNRCellDU,VS.SinrAvgDb"
    params = {**WINDOW, "cell_id": SLEEPER, "measurements": names, "limit": 100}
    items = api.get("/v1/pm", params=params).json()["items"]
    assert len(items) == 60 and {r["cell_id"] for r in items} == {SLEEPER}
    du = [r for r in items if r["meas_obj_class"] == "NRCellDU"]
    cu = [r for r in items if r["meas_obj_class"] == "NRCellCU"]
    assert {tuple(r["measurements"]) for r in du} == {("DRB.MeanActiveUeDl", "CellAvailNRCellDU")}
    assert {tuple(r["vendor_ext"]) for r in du} == {("VS.SinrAvgDb",)}
    assert {tuple(r["measurements"]) for r in cu} == {("RRC.ConnEstabAtt",)}
    # the sleeping cell: available, silent
    assert {r["measurements"]["CellAvailNRCellDU"] for r in du} == {100.0}
    assert {r["measurements"]["DRB.MeanActiveUeDl"] for r in du} == {0.0}
    peea = api.get("/v1/pm", params={**WINDOW, "meas_obj_class": "PEE", "gnb_id": 1002})
    assert {r["meas_obj_ldn"].split(",")[0] for r in peea.json()["items"]} == {
        peea.json()["items"][0]["meas_obj_ldn"].split(",")[0]
    }
    assert len(peea.json()["items"]) == 30


def test_kpi_pages_equal_the_view(api, ch) -> None:
    params = {**WINDOW, "kpis": "rrc_setup_sr,dl_prb_util", "limit": 100}
    items, pages = all_pages(api, "/v1/kpi", params)
    assert pages == 3  # 2 periods x 150 cells
    rows = ch.query(
        f"SELECT bucket_start, cell_id, rrc_setup_sr, dl_prb_util FROM {DB}.kpi_15m("
        f"run_id = '{RUN}', from = '2026-01-06 02:00:00', to = '2026-01-06 02:30:00') "
        "ORDER BY bucket_start, cell_id"
    ).result_rows
    got = [(r["bucket_start"], r["cell_id"], r["rrc_setup_sr"], r["dl_prb_util"]) for r in items]
    assert got == [(b.strftime("%Y-%m-%dT%H:%M:%SZ"), c, s, u) for b, c, s, u in rows]


def test_kpi_one_cell_equals_the_all_cell_view(api) -> None:
    one = api.get("/v1/kpi", params={**WINDOW, "cell_id": SLEEPER}).json()["items"]
    allc = api.get("/v1/kpi", params={**WINDOW, "limit": 1000}).json()["items"]
    assert one == [r for r in allc if r["cell_id"] == SLEEPER] and len(one) == 2
    assert {r["dl_prb_util"] for r in one} != {None}


def test_kpi_latest_and_gnb_level(api) -> None:
    body = api.get("/v1/kpi", params={"run_id": RUN, "latest": "true", "level": "gnb"}).json()
    assert body["window"] == {"from": "2026-01-06T02:15:00Z", "to": "2026-01-06T02:30:00Z"}
    assert [r["gnb_id"] for r in body["items"]] == [1001, 1002, 1003]
    assert all(r["pee_rops"] == 15 and r["data_energy_efficiency"] > 0 for r in body["items"])
    hour = api.get("/v1/kpi", params={"run_id": RUN, "latest": "true", "granularity": "1h"})
    assert hour.json()["window"]["to"] == "2026-01-06T02:00:00Z"  # 02:00-03:00 not closed
    assert hour.json()["items"] == []  # no data before 02:00


def test_faults_for_evaluation(api) -> None:
    items = api.get("/v1/faults", params=WINDOW).json()["items"]
    assert [(f["fault_id"], f["type"], f["label_status"]) for f in items] == [
        ("f-sleep", "sleeping_cell", "open")
    ]
    assert items[0]["start_time"] == "2026-01-06T02:00:00Z"
    other = api.get("/v1/faults", params={**WINDOW, "type": "cell_outage"}).json()
    assert other["items"] == []


def test_topology_and_runs(api) -> None:
    items, pages = all_pages(api, "/v1/topology", {"run_id": RUN, "limit": 100})
    assert pages == 4 and len(items) == 306
    keys = [(r["meas_obj_class"], r["dn"]) for r in items]
    assert keys == sorted(keys)
    cell = api.get("/v1/topology", params={"run_id": RUN, "cell_id": SLEEPER}).json()["items"]
    assert {r["meas_obj_class"] for r in cell} == {"NRCellDU", "NRCellCU"}
    assert all(r["neighbour_dns"] for r in cell)
    assert {r["timezone"] for r in items} == {"America/Los_Angeles"}
    runs = api.get("/v1/runs").json()["items"]
    assert [(r["run_id"], r["status"], r["start_utc"]) for r in runs] == [
        (RUN, "started", "2026-01-05T08:00:00Z")
    ]
    resp = api.get("/v1/topology", params={"run_id": "not-a-run"})
    assert resp.status_code == 404


def test_actions_pages_filters_and_redelivery(api, ch) -> None:
    sample = json.loads((REPO_ROOT / "schemas/samples/rapp-action.alert.sample.json").read_text())
    recs = [
        dict(
            sample,
            run_id=RUN,
            action_id=f"00000000-0000-5000-8000-{i:012d}",
            data_time=f"2026-01-06T02:{i:02d}:00Z",
            confidence="confirmed" if i % 2 else "suspected",
            recommended_action=None if i % 2 == 0 else "cell_restart",
        )
        for i in range(7)
    ]
    recs.append(dict(recs[0], action_type="sleeping_cell.cleared", record_type="alert",
                     action_id="00000000-0000-5000-8000-999999999999"))  # fmt: skip
    insert(ch, "rapp_actions_ingest", recs)
    insert(ch, "rapp_actions_ingest", [dict(recs[1], published_at="2026-12-19T13:00:00.000Z")])
    params = {**WINDOW, "rapp_id": "sleeping-cell", "limit": 3}
    items, pages = all_pages(api, "/v1/actions", params)
    assert pages == 3 and len(items) == 8  # the redelivered record counts once (FINAL)
    keys = [(a["data_time"], a["action_id"]) for a in items]
    assert keys == sorted(keys)
    assert items[0]["evidence"]["silent_minutes"] == 5
    by_id = {a["action_id"]: a for a in items}
    assert by_id[recs[0]["action_id"]]["recommended_action"] is None
    assert by_id[recs[1]["action_id"]]["recommended_action"] == "cell_restart"
    # rapp_actions keeps the first publication of an action_id
    assert by_id[recs[1]["action_id"]]["published_at"].startswith("2026-12-19T12:00:00")
    cleared = api.get(
        "/v1/actions", params={**WINDOW, "action_type": "sleeping_cell.cleared"}
    ).json()["items"]
    assert [a["action_id"] for a in cleared] == ["00000000-0000-5000-8000-999999999999"]
    other = {**WINDOW, "rapp_id": "energy-saving"}
    assert api.get("/v1/actions", params=other).json()["items"] == []
    by_dn = {**WINDOW, "dn": sample["target_dn"], "record_type": "control"}
    assert api.get("/v1/actions", params=by_dn).json()["items"] == []


def test_dashboard_rapp_episode_annotations_run(ch) -> None:
    """The Faults over KPIs annotation queries of rApp episodes, with Grafana's macros filled
    in: one closed and one open episode on the selected cell, one on another cell."""
    sample = json.loads((REPO_ROOT / "schemas/samples/rapp-action.alert.sample.json").read_text())
    dn = sample["target_dn"]

    def alert(i: int, ep: str, at: str, kind: str, target: str = dn) -> dict:
        ids = (f"00000000-0000-5000-8000-{i:012d}", str(uuid5(NAMESPACE_URL, ep)))
        return dict(sample, run_id="it-anno", action_id=ids[0], episode_id=ids[1],
                    episode_start="2026-01-06T02:00:00Z", data_time=at, target_dn=target,
                    action_type=f"sleeping_cell.{kind}")  # fmt: skip

    insert(ch, "rapp_actions_ingest", [
        alert(1, "ep-closed", "2026-01-06T02:04:00Z", "detected"),
        alert(2, "ep-closed", "2026-01-06T02:30:00Z", "cleared"),
        alert(3, "ep-open", "2026-01-06T05:04:00Z", "detected"),
        alert(4, "ep-other", "2026-01-06T02:04:00Z", "detected", target="other-dn"),
    ])  # fmt: skip
    dash = json.loads((REPO_ROOT / "dashboards/grafana/faults-over-kpis.json").read_text())
    anns = [a for a in dash["annotations"]["list"] if "rapp_actions" in str(a.get("target"))]
    fill = {
        "${run}": "it-anno",
        "$__fromTime": "toDateTime64('2026-01-06 00:00:00', 0, 'UTC')",
        "$__toTime": "toDateTime64('2026-01-07 00:00:00', 0, 'UTC')",
        "${scope}": "cell",
        "${gnb}": "1001",
        "${du_ldn}": dn,
        "${cu_ldn}": "cu",
        "default.": f"{DB}.",
    }
    rows = {}
    for a in anns:
        sql = a["target"]["rawSql"]
        for k, v in fill.items():
            sql = sql.replace(k, v)
        rows[a["name"]] = ch.query(sql + " ORDER BY timeEnd").result_rows
    confirmed = rows["rApp episode (confirmed)"]
    assert rows["rApp episode (suspected)"] == []
    assert [(str(r[0]), str(r[1])) for r in confirmed] == [
        ("2026-01-06 02:00:00", "2026-01-06 02:30:00"),
        ("2026-01-06 02:00:00", "2026-01-06 05:04:00"),
    ]
    closed, open_ = (str(uuid5(NAMESPACE_URL, e)) for e in ("ep-closed", "ep-open"))
    assert confirmed[0][2] == f"sleeping-cell: confirmed sleeping_cell, episode {closed}"
    assert confirmed[1][2] == f"sleeping-cell: confirmed sleeping_cell (open), episode {open_}"
