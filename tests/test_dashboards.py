"""Static checks of the Grafana dashboards (dashboards/grafana/*.json)."""

from __future__ import annotations

import json
import re

from .conftest import REPO_ROOT

DASH = REPO_ROOT / "dashboards/grafana"
FAULTS = json.loads((DASH / "faults-over-kpis.json").read_text())
EVENT_TYPES = json.loads((REPO_ROOT / "schemas/event-record.schema.json").read_text())[
    "properties"
]["type"]["enum"]


def sqls(d: dict) -> list[str]:
    out = [t["rawSql"] for p in d["panels"] for t in p.get("targets", [])]
    out += [a["target"]["rawSql"] for a in d["annotations"]["list"] if "target" in a]
    return out


def test_dashboards_are_valid_json_with_unique_uids() -> None:
    uids = [json.loads(f.read_text())["uid"] for f in sorted(DASH.glob("*.json"))]
    assert len(uids) == len(set(uids))


def test_every_view_query_passes_the_run_and_the_dashboard_range() -> None:
    views = 0
    for sql in sqls(FAULTS):
        for m in re.finditer(
            r"default\.(kpi_cell_|kpi_gnb_|kpi_|pm_)\$\{res\}\(|default\.fault_periods\(", sql
        ):
            views += 1
            args = sql[m.end() : m.end() + 400].split("\n")[0]
            assert "run_id = '${run}'" in args, sql
            assert "$__fromTime" in args and "$__toTime" in args, sql
    assert views >= 12
    assert not any("FROM default.pm_1m" in s and "$__timeFilter" in s for s in sqls(FAULTS))


def test_one_coloured_annotation_query_per_fault_type() -> None:
    anns = [
        a
        for a in FAULTS["annotations"]["list"]
        if "fault_periods" in a.get("target", {}).get("rawSql", "")
    ]
    types = [re.search(r"WHERE type = '(\w+)'", a["target"]["rawSql"]).group(1) for a in anns]
    assert sorted(types) == sorted(EVENT_TYPES)
    assert len({a["iconColor"] for a in anns}) == len(anns)
    for a in anns:
        sql = a["target"]["rawSql"]
        assert "AS time" in sql and "AS timeEnd" in sql and "AS text" in sql


def test_rapp_episode_annotations_per_confidence() -> None:
    anns = [a for a in FAULTS["annotations"]["list"] if "rapp_actions" in str(a.get("target"))]
    assert [a["name"] for a in anns] == ["rApp episode (confirmed)", "rApp episode (suspected)"]
    colours = {a["iconColor"] for a in FAULTS["annotations"]["list"] if "target" in a}
    assert len(colours) == len([a for a in FAULTS["annotations"]["list"] if "target" in a])
    for a, conf in zip(anns, ("confirmed", "suspected"), strict=True):
        sql = a["target"]["rawSql"]
        assert f"confidence = '{conf}'" in sql and "run_id = '${run}'" in sql
        assert "AS time" in sql and "AS timeEnd" in sql and "AS text" in sql
        assert "record_type = 'alert'" in sql and "GROUP BY rapp_id, episode_id" in sql


def test_variables_chain_run_gnb_cell_and_the_fault_table_flags_label_status() -> None:
    v = {x["name"]: x for x in FAULTS["templating"]["list"]}
    assert "${run}" in v["gnb"]["query"]["rawSql"]
    assert "${run}" in v["cell"]["query"]["rawSql"] and "${gnb}" in v["cell"]["query"]["rawSql"]
    link = FAULTS["links"][0]["url"]
    assert "from=${run_from_ms}" in link and "to=${run_to_ms}" in link
    table = next(p for p in FAULTS["panels"] if p["type"] == "table")
    assert "label_status" in table["targets"][0]["rawSql"]
    over = next(
        o for o in table["fieldConfig"]["overrides"] if o["matcher"]["options"] == "label_status"
    )
    mappings = next(p["value"] for p in over["properties"] if p["id"] == "mappings")
    assert {"type": "regex", "options": {"pattern": "^(?!ok$).+$",
            "result": {"color": "red", "index": 1}}} in mappings  # fmt: skip


def test_committed_dashboard_matches_its_generator() -> None:
    import subprocess
    import sys

    gen = REPO_ROOT / "dashboards/gen_faults_over_kpis.py"
    assert subprocess.run([sys.executable, str(gen), "--check"]).returncode == 0


def test_cell_panels_filter_on_the_cell_dns() -> None:
    """Cell panels read kpi_cell_* with the cell's DU and CU DNs (pm_1m sort key), never the
    all-cell kpi_* views filtered on cell_id afterwards."""
    cell = [
        t["rawSql"]
        for p in FAULTS["panels"]
        for t in p.get("targets", [])
        if "kpi_cell_" in t["rawSql"]
    ]
    assert len(cell) == 6
    for sql in cell:
        assert "du_ldn = '${du_ldn}', cu_ldn = '${cu_ldn}'" in sql
    assert not any("cell_id = '${cell}'" in s for s in sqls(FAULTS))
    # cell counters from the pm rollup: filtered on the DN (pushed down to the pm_1m sort key)
    pm_cell = {
        p["title"]: p["targets"][0]["rawSql"]
        for p in FAULTS["panels"]
        if "meas_obj_ldn = '${" in p.get("targets", [{}])[0].get("rawSql", "")
    }
    assert pm_cell.keys() == {"Active UEs (DRB.MeanActiveUeDl)", "RRC attempts (RRC.ConnEstabAtt)"}
    assert (
        "meas_obj_class = 'NRCellDU' AND meas_obj_ldn = '${du_ldn}'"
        in pm_cell["Active UEs (DRB.MeanActiveUeDl)"]
    )
    assert (
        "meas_obj_class = 'NRCellCU' AND meas_obj_ldn = '${cu_ldn}'"
        in pm_cell["RRC attempts (RRC.ConnEstabAtt)"]
    )
