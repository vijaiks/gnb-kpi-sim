"""ClickHouse integration tests for P5.0 c: NRCellRelation views and KPIs, the KPI input columns,
and the retainability percentage. Same throwaway database and first hour as test_clickhouse.py.
"""

from __future__ import annotations

import os
from collections import defaultdict

import pytest

from sim.config import load_scenario
from sim.tools.gen_sql import _kpi_col, kpi_input_names
from sim.topology import build_topology

from ..conftest import REPO_ROOT
from .conftest import DB
from .test_clickhouse import RUN, first_hour_records, ingest

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.skipif(not os.environ.get("CH_IT_HOST"), reason="CH_IT_HOST not set"),
]
SCN = load_scenario(REPO_ROOT / "config/scenario-1.v2.json")
WINDOW = "run_id = 'it-run', from = '2026-01-05 08:00:00', to = '2026-01-05 09:00:00'"
REQ, SUCC = "MM.HoExeIntraReq", "MM.HoExeIntraSucc"


@pytest.fixture(scope="module")
def loaded(ch):
    records = first_hour_records()
    ingest(ch, [r for rop in records for r in rop])
    return records


def _q(ch, sql: str) -> list[tuple]:
    return ch.query(sql).result_rows


def test_relation_1m_has_one_row_per_relation_and_minute_matching_the_records(ch, loaded) -> None:
    want = {}
    for rop in loaded:
        for r in rop:
            for rel in r.get("relations", []):
                want[(r["begin_time"][:19].replace("T", " "), rel["meas_obj_ldn"])] = (
                    r["cell_id"],
                    rel["measurements"][REQ],
                    rel["measurements"][SUCC],
                )
    rows = _q(
        ch,
        f"SELECT toString(begin_time), meas_obj_ldn, cell_id, counters['{REQ}'], "
        f"counters['{SUCC}'] FROM {DB}.pm_relation_1m({WINDOW})",
    )
    assert len(want) == 60 * 1190 and len(rows) == len(want)
    got = {(t, dn): (c, req, succ) for t, dn, c, req, succ in rows}
    assert got == want


def test_relations_sum_to_the_cell_handover_counters_every_minute(ch, loaded) -> None:
    rows = _q(
        ch,
        f"""
        SELECT c.begin_time, c.cell_id, c.req, c.succ, r.req, r.succ
        FROM (SELECT begin_time, cell_id, counters['{REQ}'] AS req, counters['{SUCC}'] AS succ
              FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}' AND meas_obj_class = 'NRCellCU') c
        INNER JOIN (SELECT begin_time, cell_id, sum(counters['{REQ}']) AS req,
                    sum(counters['{SUCC}']) AS succ
                    FROM {DB}.pm_relation_1m({WINDOW}) GROUP BY begin_time, cell_id) r
        USING (begin_time, cell_id)
        """,
    )
    assert len(rows) == 60 * 150
    bad = [r for r in rows if (r[2], r[3]) != (r[4], r[5])]
    assert not bad, bad[:3]
    assert sum(r[2] for r in rows) > 0


def test_relation_targets_are_the_topology_neighbours(ch, loaded) -> None:
    topo = build_topology(SCN)
    cu_dn = {c.cell_id: SCN.pm.dn_format.NRCellCU.format(gnb_id=c.gnb_id, index=c.index)
             for c in topo.cells}  # fmt: skip
    want = {c.cell_id: sorted(n for n in c.neighbours if n.split("-")[0] == c.cell_id.split("-")[0])
            for c in topo.cells}  # fmt: skip
    got: dict[str, list[str]] = defaultdict(list)
    for cell, target, target_ldn in _q(
        ch,
        f"SELECT DISTINCT cell_id, target_cell_id, target_ldn FROM {DB}.pm_relation_1m({WINDOW})",
    ):
        assert target_ldn == cu_dn[target]
        got[cell].append(target)
    assert {k: sorted(v) for k, v in got.items()} == want


@pytest.mark.parametrize("suffix,minutes", [("15m", 15), ("1h", 60)])
def test_relation_rollups_are_sums_of_minutes(ch, loaded, suffix, minutes) -> None:
    rows = _q(
        ch,
        f"""
        SELECT a.rops, a.req, a.succ, b.n, b.req, b.succ
        FROM (SELECT bucket_start, meas_obj_ldn, rops, counters['{REQ}'] AS req,
                     counters['{SUCC}'] AS succ FROM {DB}.pm_relation_{suffix}({WINDOW})) a
        INNER JOIN (SELECT toStartOfInterval(begin_time, INTERVAL {minutes} MINUTE)
                           AS bucket_start, meas_obj_ldn, count() AS n,
                           sum(counters['{REQ}']) AS req, sum(counters['{SUCC}']) AS succ
                    FROM {DB}.pm_relation_1m({WINDOW}) GROUP BY bucket_start, meas_obj_ldn) b
        USING (bucket_start, meas_obj_ldn)
        """,
    )
    assert len(rows) == 1190 * 60 // minutes
    assert all(r[0] == minutes == r[3] and r[1:3] == r[4:6] for r in rows)


def test_relation_kpi_is_succ_over_req_per_relation(ch, loaded) -> None:
    rows = _q(
        ch,
        f"""
        SELECT k.relation_ho_success_rate, k.rel_rops, r.req, r.succ, k.cell_id, r.cell_id
        FROM {DB}.kpi_relation_15m({WINDOW}) k
        INNER JOIN (SELECT bucket_start, meas_obj_ldn, any(cell_id) AS cell_id,
                           counters['{REQ}'] AS req, counters['{SUCC}'] AS succ
                    FROM {DB}.pm_relation_15m({WINDOW})
                    GROUP BY bucket_start, meas_obj_ldn, req, succ) r
        USING (bucket_start, meas_obj_ldn)
        """,
    )
    assert len(rows) == 1190 * 4
    for kpi, rops, req, succ, c1, c2 in rows:
        assert rops == 15 and c1 == c2
        if req == 0:
            assert kpi is None
        else:
            assert kpi == pytest.approx(100.0 * succ / req, rel=1e-12)
    assert any(r[0] is not None and r[0] < 100 for r in rows)


def test_kpi_input_columns_equal_the_map_values(ch, loaded) -> None:
    names = kpi_input_names(SCN)
    assert len(names) >= 30
    checks = []
    for n in names:
        _, column, _ = SCN.pm.locate(n)
        checks.append(f"countIf({_kpi_col(SCN, n)} != {column}['{n}'])")
    row = _q(ch, f"SELECT count(), {', '.join(checks)} FROM {DB}.pm_1m WHERE run_id = '{RUN}'")[0]
    assert row[0] >= 60 * 306 and set(row[1:]) == {0}


def test_retained_pct_is_one_minus_releases_over_established(ch, loaded) -> None:
    rows = _q(
        ch,
        f"""
        SELECT k.drb_retained_pct, h.rel, h.succ
        FROM {DB}.kpi_15m({WINDOW}) k
        INNER JOIN (SELECT toStartOfInterval(begin_time, INTERVAL 15 MINUTE) AS bucket_start,
                           cell_id, sum(counters['DRB.RelActNbr']) AS rel,
                           sum(counters['DRB.EstabSucc']) AS succ
                    FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}' AND meas_obj_class = 'NRCellCU'
                    GROUP BY bucket_start, cell_id) h
        USING (bucket_start, cell_id)
        """,
    )
    assert len(rows) == 150 * 4
    for kpi, rel, succ in rows:
        assert kpi == pytest.approx(100.0 * (1.0 - rel / succ), rel=1e-12)


def test_catalog_labels_the_new_operator_kpis(ch) -> None:
    rows = {
        r[0]: r[1:] for r in _q(ch, f"SELECT id, kpi, clause, level, status FROM {DB}.kpi_catalog")
    }
    kpi, clause, level, status = rows["relation_ho_success_rate"]
    assert "(operator KPI)" in kpi and clause == "based on 28.554 6.6.1, per NRCellRelation"
    assert (level, status) == ("relation", "available")
    kpi, clause, level, status = rows["drb_retained_pct"]
    assert "(operator KPI)" in kpi and clause == "based on 28.554 6.5.2"
    assert (level, status) == ("cell", "available")
