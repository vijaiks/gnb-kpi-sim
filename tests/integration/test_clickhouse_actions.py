"""ClickHouse integration, Phase 4 P4.0: the topology table (ran.topology.v1) and rapp_actions
(rapp.action.v1), loaded through their Null ingest tables as the Kafka MVs would."""

from __future__ import annotations

import copy
import json
import os

import pytest

from sim.config import parse_scenario
from sim.output.topology import topology_records
from sim.topology import build_topology

from ..conftest import REPO_ROOT
from .conftest import DB

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.skipif(not os.environ.get("CH_IT_HOST"), reason="CH_IT_HOST not set"),
]
SAMPLES = {
    name: json.loads((REPO_ROOT / f"schemas/samples/rapp-action.{name}.sample.json").read_text())
    for name in ("alert", "control", "control-result")
}


def insert(ch, table: str, records: list[dict | str]) -> None:
    rows = [[r if isinstance(r, str) else json.dumps(r, separators=(",", ":"))] for r in records]
    ch.insert(f"{DB}.{table}", rows, column_names=["raw"])


def errors(ch, needle: str) -> int:
    return int(ch.command(f"SELECT count() FROM {DB}.pm_kafka_errors WHERE raw LIKE '%{needle}%'"))


@pytest.fixture(scope="module")
def topo_records():
    scn = parse_scenario(json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text()))
    topo = build_topology(scn)
    recs = topology_records(scn, topo, "it-topo", "a" * 64, "2026-12-19T12:00:00.000Z")
    return topo, recs


def test_topology_rows_neighbours_and_redelivery(ch, topo_records) -> None:
    topo, recs = topo_records
    insert(ch, "topology_ingest", recs)
    later = [dict(r, published_at="2026-12-19T12:00:05.000Z") for r in recs]
    insert(ch, "topology_ingest", later)  # published again: collapses under FINAL
    n = ch.query(
        f"SELECT meas_obj_class, count() FROM {DB}.topology FINAL WHERE run_id = 'it-topo' "
        "GROUP BY meas_obj_class ORDER BY meas_obj_class"
    ).result_rows
    cells, gnbs = len(topo.cells), len(topo.gnb_objects) // 2
    assert dict(n) == {"GNBCUUPFunction": gnbs, "NRCellCU": cells, "NRCellDU": cells, "PEE": gnbs}
    c = topo.by_id()["gnb1001-c003"]
    row = ch.query(
        f"SELECT gnb_id, cell_id, persona, carrier, neighbour_cell_ids, neighbour_dns, "
        f"toString(published_at) FROM {DB}.topology FINAL "
        f"WHERE run_id = 'it-topo' AND dn = '{c.du_ldn}'"
    ).result_rows
    index = topo.by_id()
    assert row == [
        (
            c.gnb_id,
            c.cell_id,
            c.persona,
            c.carrier,
            list(c.neighbours),
            [index[n].du_ldn for n in c.neighbours],
            "2026-12-19 12:00:05.000",
        )
    ]
    tz = ch.query(f"SELECT DISTINCT timezone FROM {DB}.topology FINAL WHERE run_id = 'it-topo'")
    assert tz.result_rows == [("America/Los_Angeles",)]
    old = [{k: v for k, v in r.items() if k != "timezone"} for r in recs[:1]]
    insert(ch, "topology_ingest", [dict(old[0], run_id="it-topo-v2")])  # schema version 2
    tz = ch.query(f"SELECT timezone FROM {DB}.topology FINAL WHERE run_id = 'it-topo-v2'")
    assert tz.result_rows == [("",)]
    gnb = ch.query(
        f"SELECT cell_id, persona, length(neighbour_dns) FROM {DB}.topology FINAL "
        f"WHERE run_id = 'it-topo' AND meas_obj_class = 'PEE' LIMIT 1"
    ).result_rows
    assert gnb == [("", "", 0)]  # nulls of gNB-level objects become ''


def test_topology_bad_records_go_to_errors(ch, topo_records) -> None:
    _, recs = topo_records
    bad = dict(recs[0], run_id="it-topo-bad", meas_obj_class="NRCellXX")
    insert(ch, "topology_ingest", [bad, "{not json"])
    assert int(ch.command(f"SELECT count() FROM {DB}.topology WHERE run_id = 'it-topo-bad'")) == 0
    assert errors(ch, "it-topo-bad") == 1 and errors(ch, "{not json") == 1


def test_rapp_actions_fields_of_each_record_type(ch) -> None:
    insert(ch, "rapp_actions_ingest", list(SAMPLES.values()))
    rows = ch.query(
        f"SELECT record_type, action_type, producer, episode_id, toString(data_time), "
        f"toString(episode_start), confidence, JSONExtractUInt(evidence, 'silent_minutes'), "
        f"recommended_action, reason, status, toString(effective_rop), reject_reason "
        f"FROM {DB}.rapp_actions FINAL WHERE run_id = 'p4-90d' ORDER BY record_type"
    ).result_rows
    a, c, r = SAMPLES["alert"], SAMPLES["control"], SAMPLES["control-result"]
    assert rows == [
        ("alert", "sleeping_cell.detected", "sleeping-cell", a["episode_id"],
         "2026-02-13 17:03:00", "2026-02-13 16:59:00", "confirmed", 5, "cell_restart", "", "",
         None, ""),
        ("control", "cell_sleep", "energy-saving", c["episode_id"], "2026-01-06 09:30:00", None,
         "", 0, "", "night_low_load", "", None, ""),
        ("control_result", "cell_sleep", "sim", r["episode_id"], "2026-01-06 09:30:00", None,
         "", 0, "", "", "applied", "2026-01-06 09:32:00", ""),
    ]  # fmt: skip
    # a request and its result share the action_id
    ids = ch.query(
        f"SELECT record_type, action_id FROM {DB}.rapp_actions FINAL "
        f"WHERE run_id = 'p4-90d' AND record_type != 'alert' ORDER BY record_type"
    ).result_rows
    assert ids[0][1] == ids[1][1] == c["action_id"]


def test_rapp_actions_keep_the_first_record_of_an_action_id(ch) -> None:
    first = dict(SAMPLES["control"], run_id="it-dup", published_at="2026-12-19T12:00:00.000Z")
    again = dict(first, published_at="2026-12-19T12:00:09.000Z", reason="changed")
    earlier_late = dict(first, published_at="2026-12-19T11:59:00.000Z", reason="earliest")
    insert(ch, "rapp_actions_ingest", [first, again])
    insert(ch, "rapp_actions_ingest", [earlier_late])  # arrives last, published first
    rows = ch.query(
        f"SELECT reason, toString(published_at) FROM {DB}.rapp_actions FINAL "
        f"WHERE run_id = 'it-dup'"
    ).result_rows
    assert rows == [("earliest", "2026-12-19 11:59:00.000")]


@pytest.mark.parametrize(
    ("label", "changes"),
    [
        ("alert-ctl-type", {"record_type": "alert", "action_type": "cell_sleep"}),
        ("ctl-alert-type", {"action_type": "sleeping_cell.detected"}),
        ("result-no-status", {"record_type": "control_result", "status": "maybe"}),
        ("uuid4-id", {"action_id": "0b5e8a3e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"}),
        ("no-episode", {"episode_id": ""}),
        ("no-target", {"target_dn": ""}),
        ("bad-time", {"data_time": "yesterday"}),
        ("bad-type", {"record_type": "command"}),
    ],
)
def test_rapp_actions_bad_records_go_to_errors(ch, label: str, changes: dict) -> None:
    rec = copy.deepcopy(SAMPLES["control"])
    rec.update(changes, run_id=f"it-bad-{label}")
    insert(ch, "rapp_actions_ingest", [rec])
    assert (
        int(ch.command(f"SELECT count() FROM {DB}.rapp_actions WHERE run_id = 'it-bad-{label}'"))
        == 0
    )
    assert errors(ch, f"it-bad-{label}") == 1


def test_two_rapp_versions_keep_separate_records(ch) -> None:
    """Migration 020: rapp_actions is keyed by rApp version too (and the ids include it), so a
    replay by a new version does not collapse onto the old one's records."""
    from rapps.common.actions import uid

    a = SAMPLES["alert"]
    recs = []
    for v, conf in (("0.2.0", "suspected"), ("0.2.1", "confirmed")):
        aid = uid(a["rapp_id"], v, "it-versions", a["target_dn"], a["action_type"],
                  a["episode_start"])  # fmt: skip
        eid = uid(a["rapp_id"], v, "it-versions", a["target_dn"], "episode", a["episode_start"])
        recs.append(dict(a, run_id="it-versions", rapp_version=v, action_id=aid, episode_id=eid,
                         confidence=conf))  # fmt: skip
    insert(ch, "rapp_actions_ingest", recs)
    rows = ch.query(
        f"SELECT rapp_version, confidence FROM {DB}.rapp_actions FINAL "
        "WHERE run_id = 'it-versions' ORDER BY rapp_version"
    ).result_rows
    assert rows == [("0.2.0", "suspected"), ("0.2.1", "confirmed")]
    key = ch.command(
        f"SELECT sorting_key FROM system.tables WHERE database = '{DB}' AND name = 'rapp_actions'"
    )
    assert key == "run_id, rapp_id, rapp_version, action_id, record_type"
