"""ClickHouse integration tests: record parser, dedup, rollups and KPI views against hand math.

Skipped unless CH_IT_HOST is set. They apply the migrations (except the Kafka ones) into a
throwaway database `gnb_it` (`default.` is rewritten), so they never touch real data:
  CI:     a ClickHouse service container (.github/workflows/ci.yml, job integration)
  local:  make test-integration  (port-forward to the kind-dev ClickHouse)
"""

from __future__ import annotations

import copy
import json
import os
import re

import numpy as np
import pytest

from sim.config import load_scenario
from sim.counters import RecordBuilder
from sim.counters.nrcell import DU_DISTS
from sim.engine import Engine
from sim.topology import build_topology
from sim.traffic import TrafficGenerator

from ..conftest import REPO_ROOT

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.skipif(not os.environ.get("CH_IT_HOST"), reason="CH_IT_HOST not set"),
]
DB = "gnb_it"
RUN = "it-run"


def statements(sql: str) -> list[str]:
    """Split a migration into statements (each ends with ';' at the end of a line)."""
    parts = re.split(r";[ \t]*(?:\n|$)", sql)
    out = []
    for p in parts:
        body = "\n".join(line for line in p.splitlines() if not line.strip().startswith("--"))
        if body.strip():
            out.append(p.strip())
    return out


@pytest.fixture(scope="module")
def ch():
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=os.environ["CH_IT_HOST"],
        port=int(os.environ.get("CH_IT_PORT", "8123")),
        username=os.environ.get("CH_IT_USER", "default"),
        password=os.environ.get("CH_IT_PASSWORD", ""),
    )
    client.command(f"DROP DATABASE IF EXISTS {DB}")
    client.command(f"CREATE DATABASE {DB}")
    for f in sorted((REPO_ROOT / "clickhouse/migrations").glob("*.sql")):
        if "_kafka_" in f.name or f.name.startswith("000_"):
            continue
        for stmt in statements(f.read_text().replace("default.", f"{DB}.")):
            if "pm_kafka;" in stmt + ";" and "TABLE" in stmt and "pm_kafka_" not in stmt:
                continue  # DETACH/ATTACH of the Kafka engine table, which is not built here
            client.command(stmt)
    yield client
    client.command(f"DROP DATABASE IF EXISTS {DB}")
    client.close()


@pytest.fixture(scope="module")
def first_hour():
    """60 ROPs (2026-01-05 08:00-09:00 UTC) of all 300 objects, as published on ran.pm.v1."""
    scn = load_scenario(REPO_ROOT / "config/scenario-1.v2.json")
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)
    res = Engine(scn, topo).day(t)
    it = RecordBuilder(scn, topo, RUN).day(t, res)
    return [next(it) for _ in range(60)]


def ingest(ch, records) -> None:
    rows = [[json.dumps(r, separators=(",", ":"))] for r in records]
    ch.insert(f"{DB}.pm_ingest", rows, column_names=["raw"])


@pytest.fixture(scope="module")
def loaded(ch, first_hour):
    ingest(ch, [r for rop in first_hour for r in rop])
    return first_hour


def test_parser_keeps_every_record_and_value(ch, loaded) -> None:
    n = ch.command(f"SELECT count() FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}'")
    assert int(n) == 60 * 300
    rec = loaded[17][0]  # NRCellDU of gnb1001-c001 at 08:17
    row = ch.query(
        f"SELECT counters, dists, vendor_ext FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}' "
        "AND meas_obj_ldn = {ldn:String} AND begin_time = {t:DateTime64(0)}",
        parameters={"ldn": rec["meas_obj_ldn"], "t": rec["begin_time"][:19].replace("T", " ")},
    ).result_rows[0]
    counters, dists, vendor = row
    m = rec["measurements"]
    assert dists == {k: m[k] for k in DU_DISTS}
    assert counters == {k: float(v) for k, v in m.items() if k not in DU_DISTS}
    assert vendor == {k: float(v) for k, v in rec["vendor_ext"].items()}


def test_bad_messages_go_to_the_error_table(ch, loaded) -> None:
    before = int(ch.command(f"SELECT count() FROM {DB}.pm_1m"))
    ch.insert(f"{DB}.pm_ingest", [["not json"], ['{"run_id": "x"}']], column_names=["raw"])
    errors = ch.query(f"SELECT stage, raw FROM {DB}.pm_kafka_errors ORDER BY raw").result_rows
    assert errors == [("parse", "not json"), ("parse", '{"run_id": "x"}')]  # byte order
    assert int(ch.command(f"SELECT count() FROM {DB}.pm_1m")) == before
    classes = ch.query(
        f"SELECT run_id, error_class FROM {DB}.pm_kafka_errors ORDER BY raw"
    ).result_rows
    assert classes == [("", "parse"), ("x", "parse")]


def test_server_errors_are_classified_and_counted_per_run(ch, loaded) -> None:
    rec = dict(copy.deepcopy(loaded[0][0]), run_id="it-srv")
    err = "(total) memory limit exceeded: would use 3.25 GiB, maximum: 3.20 GiB."
    ch.insert(
        f"{DB}.pm_kafka_errors",
        [["kafka", "ran.pm.v1", 0, 1, err, json.dumps(rec)]],
        column_names=["stage", "kafka_topic", "kafka_partition", "kafka_offset", "error", "raw"],
    )
    rows = ch.query(
        f"SELECT parse_errors, server_errors, total_errors FROM {DB}.pm_kafka_error_counts "
        "WHERE run_id = 'it-srv'"
    ).result_rows
    assert rows == [(0, 1, 1)]


def test_duplicate_deliveries_collapse(ch, loaded) -> None:
    dup = [dict(copy.deepcopy(r), run_id="it-dup") for r in loaded[0]]
    ingest(ch, dup)
    ingest(ch, dup)  # e.g. a consumer restart re-reads an uncommitted block
    q = f"FROM {DB}.pm_1m WHERE run_id = 'it-dup'"
    assert int(ch.command(f"SELECT count() {q}")) in (300, 600)  # before merge
    assert int(ch.command(f"SELECT count() FROM {DB}.pm_1m FINAL WHERE run_id = 'it-dup'")) == 300
    ch.command(f"OPTIMIZE TABLE {DB}.pm_1m PARTITION 'it-dup' FINAL")
    assert int(ch.command(f"SELECT count() {q}")) == 300
    keys = ch.command(f"SELECT uniqExact(run_id, meas_obj_ldn, begin_time) {q}")
    assert int(keys) == 300
    # same (ldn, begin_time) in another run must not replace this run's rows under FINAL
    n = ch.command(f"SELECT count() FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}'")
    assert int(n) == 60 * 300


def hand_rollup(records: list[dict]) -> dict:
    m = [r["measurements"] for r in records]
    out: dict = {}
    if "RRC.ConnEstabAtt" in m[0]:
        out["RRC.ConnEstabAtt"] = sum(x["RRC.ConnEstabAtt"] for x in m)
        out["RRC.ConnEstabSucc"] = sum(x["RRC.ConnEstabSucc"] for x in m)
        out["RRC.ConnMax"] = max(x["RRC.ConnMax"] for x in m)
        out["RRC.ConnMean"] = float(np.mean([x["RRC.ConnMean"] for x in m]))
        return out
    v = [r["vendor_ext"] for r in records]  # NRCellDU only

    def weighted(name: str, weight: str) -> float:
        return sum(x[name] * x[weight] for x in m) / sum(x[weight] for x in m)

    out["TB.TotNbrDl"] = sum(x["TB.TotNbrDl"] for x in m)
    out["TB.ErrTotNbrUl"] = sum(x["TB.ErrTotNbrUl"] for x in m)
    out["RRU.PrbDl"] = weighted("RRU.PrbDl", "RRU.PrbAvailDl")
    out["RRU.PrbAvailDl"] = float(np.mean([x["RRU.PrbAvailDl"] for x in m]))
    out["DRB.RlcSduDelayDl"] = weighted("DRB.RlcSduDelayDl", "TB.TotNbrDl")
    out["DRB.AirIfDelayDl"] = weighted("DRB.AirIfDelayDl", "TB.TotNbrDl")
    out["DRB.MaxActiveUeDl"] = max(x["DRB.MaxActiveUeDl"] for x in m)
    out["CellAvailNRCellDU"] = float(np.mean([x["CellAvailNRCellDU"] for x in m]))
    for name in ("RRU.PrbTotDlDist", "CARR.PDSCHMCSDist"):
        out[name] = [sum(col) for col in zip(*(x[name] for x in m), strict=True)]
    out["DRB.UEThpDl"] = (
        1000.0 * sum(x["VS.ThpVolDl"] for x in v) / sum(x["VS.ThpTimeDl"] for x in v)
    )
    out["CARR.WBCQIDist"] = [
        sum(col) for col in zip(*(x["CARR.WBCQIDist"] for x in m), strict=True)
    ]
    return out


@pytest.mark.parametrize("cls_pos", [0, 1], ids=["NRCellDU", "NRCellCU"])
def test_pm_1h_matches_hand_computation_for_one_cell_one_hour(ch, loaded, cls_pos) -> None:
    cell = 40  # any cell: records are [DU, CU] per cell
    recs = [rop[2 * cell + cls_pos] for rop in loaded]
    ldn = recs[0]["meas_obj_ldn"]
    row = ch.query(
        f"SELECT rops, counters, dists FROM {DB}.pm_1h(run_id = '{RUN}', "
        "from = '2026-01-05 08:00:00', to = '2026-01-05 09:00:00') "
        "WHERE meas_obj_ldn = {ldn:String} AND bucket_start = '2026-01-05 08:00:00'",
        parameters={"ldn": ldn},
    ).result_rows
    assert len(row) == 1
    rops, counters, dists = row[0]
    assert rops == 60
    for name, expected in hand_rollup(recs).items():
        got = dists[name] if name in DU_DISTS else counters[name]
        assert got == pytest.approx(expected, rel=1e-9), name


def test_kpi_15m_rrc_setup_success_rate_matches_hand(ch, loaded) -> None:
    cell = 7
    cu = [rop[2 * cell + 1] for rop in loaded[15:30]]  # 08:15-08:30
    att = sum(r["measurements"]["RRC.ConnEstabAtt"] for r in cu)
    succ = sum(r["measurements"]["RRC.ConnEstabSucc"] for r in cu)
    got = ch.query(
        f"SELECT rrc_setup_sr, du_rops, cu_rops FROM {DB}.kpi_15m(run_id = '{RUN}', "
        "from = '2026-01-05 08:00:00', to = '2026-01-05 09:00:00') "
        "WHERE cell_id = {c:String} AND bucket_start = '2026-01-05 08:15:00'",
        parameters={"c": cu[0]["cell_id"]},
    ).result_rows[0]
    assert got[0] == pytest.approx(100.0 * succ / att, rel=1e-12)
    assert got[1:] == (15, 15)


def test_view_parameters_select_run_and_time_window(ch, loaded) -> None:
    ldn = loaded[0][0]["meas_obj_ldn"]
    q = (
        f"SELECT bucket_start, rops FROM {DB}.pm_15m(run_id = {{r:String}}, "
        "from = '2026-01-05 08:15:00', to = '2026-01-05 08:45:00') "
        "WHERE meas_obj_ldn = {ldn:String} ORDER BY bucket_start"
    )
    rows = ch.query(q, parameters={"r": RUN, "ldn": ldn}).result_rows
    assert [(str(b), n) for b, n in rows] == [
        ("2026-01-05 08:15:00", 15),
        ("2026-01-05 08:30:00", 15),
    ]
    assert ch.query(q, parameters={"r": "no-such-run", "ldn": ldn}).result_rows == []
    n = ch.command(
        f"SELECT count() FROM {DB}.kpi_1h(run_id = '{RUN}', "
        "from = '2026-01-05 08:00:00', to = '2026-01-05 09:00:00')"
    )
    assert int(n) == 150


def test_kpi_catalog_lists_available_and_pending(ch) -> None:
    rows = dict(ch.query(f"SELECT id, status FROM {DB}.kpi_catalog").result_rows)
    assert rows["rrc_setup_sr"] == "available" and rows["dl_ue_thp"] == "available"
    assert rows["cell_availability"] == "available" and rows["ul_residual_bler"] == "available"
    for kpi in ("total_drb_accessibility", "drb_retainability", "ho_success_rate"):
        assert rows[kpi] == "available", kpi  # NRCellCU counters (Phase 3 step 5)
    assert rows["data_energy_efficiency"].startswith("pending")  # PEE records: step 6


def test_weighted_avg_is_null_when_the_weight_is_zero(ch, loaded) -> None:
    """One cell-hour with PrbAvailDl = 0 and no TBs (an outage): the PRB% and delay rollups
    have no weight and are NULL (not 0, not NaN); sums stay 0."""
    recs = [copy.deepcopy(rop[2 * 3]) for rop in loaded]
    for r in recs:
        r["run_id"] = "it-null"
        r["measurements"].update({"RRU.PrbAvailDl": 0, "RRU.PrbDl": 0, "TB.TotNbrDl": 0})
    ingest(ch, recs)
    got = ch.query(
        f"SELECT counters['RRU.PrbDl'], counters['DRB.AirIfDelayDl'], counters['TB.TotNbrDl'], "
        f"mapContains(counters, 'RRU.PrbDl') FROM {DB}.pm_1h(run_id = 'it-null', "
        "from = '2026-01-05 08:00:00', to = '2026-01-05 09:00:00')"
    ).result_rows
    assert got == [(None, None, 0.0, 1)]
