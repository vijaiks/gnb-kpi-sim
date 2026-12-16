"""ClickHouse integration, Phase 3 step 8: ran_events, fault_periods, the label check, and the
new KPI views (dl_delay_du, high_load_ratio, integrated_dl_delay, data_energy_efficiency)
against hand math, including outage hours.

One busy hour of a run without random faults and three scheduled ones, as a run stopped at
local 19:00 (run minute 1140) would deliver it: PM records of run minutes 1080-1139 (local
18:00-19:00 = 02:00-03:00 UTC) and every label the run publishes up to the stop.
  f-part   cell outage gnb1001-c005, 18:20-18:45: a partial outage hour
  f-full   cell outage gnb1001-c006, 18:00-19:00: a whole outage hour, ends at the stop
  f-trunc  transport bottleneck gNB 1002, 18:30-19:30: truncated at the stop (19:00)
  f-sleep  sleeping cell gnb1003-c010, 18:00-19:00: PRB use at the idle floor all hour
"""

from __future__ import annotations

import copy
import json
import math
import os
from itertools import islice

import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.labels import LabelTracker
from sim.pipeline import DayPipeline
from sim.topology import build_topology

from ..conftest import REPO_ROOT
from .conftest import DB

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.skipif(not os.environ.get("CH_IT_HOST"), reason="CH_IT_HOST not set"),
]
RUN = "it-fault"
DAY0 = "2026-01-05"
FIRST, STOP = 1080, 1140  # run minutes (local 18:00, 19:00)
HOUR = {"from": "2026-01-06 02:00:00", "to": "2026-01-06 03:00:00"}  # UTC
FAULTS = [
    {"fault_id": "f-part", "type": "cell_outage", "cell_id": "gnb1001-c005",
     "start": f"{DAY0}T18:20:00", "duration_min": 25},
    {"fault_id": "f-full", "type": "cell_outage", "cell_id": "gnb1001-c006",
     "start": f"{DAY0}T18:00:00", "duration_min": 60},
    {"fault_id": "f-trunc", "type": "transport_bottleneck", "gnb_id": 1002,
     "start": f"{DAY0}T18:30:00", "duration_min": 60, "capacity_cap_pct": 40},
    {"fault_id": "f-sleep", "type": "sleeping_cell", "cell_id": "gnb1003-c010",
     "start": f"{DAY0}T18:00:00", "duration_min": 60},
]  # fmt: skip
GNB_COLS = "integrated_dl_delay, data_energy_efficiency, du_rops, cu_rops, cuup_rops, pee_rops"
HIGH_BIN, EFFECTIVE_BIN = 8, 1  # PRBTH1 80 %, PRBTH2 10 % on 10 % bins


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
    rops = list(islice(it, FIRST, STOP))
    tracker = LabelTracker(RUN, topo, pipe.start_utc)
    tracker.add_day(day)
    labels = [lab for m in range(STOP) for lab in tracker.at(m)] + tracker.finish(STOP)
    return rops, labels


def insert(ch, table: str, records: list[dict]) -> None:
    rows = [[json.dumps(r, separators=(",", ":"))] for r in records]
    ch.insert(f"{DB}.{table}", rows, column_names=["raw"])


@pytest.fixture(scope="module")
def loaded(ch, run):
    rops, labels = run
    insert(ch, "pm_ingest", [r for rop in rops for r in rop])
    insert(ch, "ran_events_ingest", labels)
    insert(ch, "ran_events_ingest", labels)  # re-delivery collapses under FINAL
    return run


def recs(rops: list[list[dict]], cls: str, **match) -> list[dict]:
    return [
        r
        for rop in rops
        for r in rop
        if r["meas_obj_class"] == cls and all(r[k] == v for k, v in match.items())
    ]


def ratio(num: float, den: float) -> float | None:
    return num / den if den else None


def hand_dl_delay_du(du: list[dict]) -> float | None:
    """sum((RlcSduDelayDl + AirIfDelayDl) * TB.TotNbrDl) / sum(TB.TotNbrDl)."""
    m = [r["measurements"] for r in du]
    num = sum((x["DRB.RlcSduDelayDl"] + x["DRB.AirIfDelayDl"]) * x["TB.TotNbrDl"] for x in m)
    return ratio(num, sum(x["TB.TotNbrDl"] for x in m))


def hand_high_load(du: list[dict]) -> float | None:
    d = [r["measurements"]["RRU.PrbTotDlDist"] for r in du]
    return ratio(sum(sum(x[HIGH_BIN:]) for x in d), sum(sum(x[EFFECTIVE_BIN:]) for x in d))


def hand_integrated(cuup: list[dict], du: list[dict]) -> float | None:
    """CU-UP part (SDU-weighted PdcpSduDelayDl) + DU part (TB-weighted, over all cells)."""
    n = [r["vendor_ext"]["VS.PdcpSduNbrDl"] for r in cuup]
    d = [r["measurements"].get("DRB.PdcpSduDelayDl", 0.0) for r in cuup]
    cu_part = ratio(sum(a * b for a, b in zip(d, n, strict=True)), sum(n))
    du_part = hand_dl_delay_du(du)
    return None if cu_part is None or du_part is None else cu_part + du_part


def hand_ee(cu: list[dict], pee: list[dict]) -> float | None:
    vol = sum(r["measurements"]["DRB.PdcpSduVolumeDL"] for r in cu)
    vol += sum(r["measurements"]["DRB.PdcpSduVolumeUL"] for r in cu)
    e = ratio(vol, sum(r["measurements"]["PEE.Energy"] for r in pee))
    return None if e is None else 0.2777777777777778 * e


def kpi_rows(ch, view: str, key: str, value, cols: str) -> list[tuple]:
    return ch.query(
        f"SELECT bucket_start, {cols} FROM {DB}.{view}(run_id = '{RUN}', "
        f"from = '{HOUR['from']}', to = '{HOUR['to']}') WHERE {key} = {{v:String}} "
        "ORDER BY bucket_start",
        parameters={"v": str(value)},
    ).result_rows


def same(got, expected) -> bool:
    if expected is None:
        return got is None
    return got is not None and not math.isnan(got) and got == pytest.approx(expected, rel=1e-9)


# --- labels ---------------------------------------------------------------------------------


def test_fault_periods_pair_start_and_end_labels(ch, loaded) -> None:
    rows = ch.query(
        f"SELECT fault_id, type, toString(start_time), toString(planned_end), "
        "toString(end_time), truncated, start_labels, end_labels, label_status "
        f"FROM {DB}.fault_periods(run_id = '{RUN}', from = '2026-01-05 00:00:00', "
        "to = '2026-01-07 00:00:00') WHERE type != 'scenario_event' ORDER BY fault_id"
    ).result_rows
    t = "2026-01-06 0{}:{}:00"
    assert rows == [
        ("f-full", "cell_outage", t.format(2, "00"), t.format(3, "00"), t.format(3, "00"),
         0, 1, 1, "ok"),  # ends exactly at the stop: not truncated
        ("f-part", "cell_outage", t.format(2, 20), t.format(2, 45), t.format(2, 45), 0, 1, 1, "ok"),
        ("f-sleep", "sleeping_cell", t.format(2, "00"), t.format(3, "00"), t.format(3, "00"),
         0, 1, 1, "ok"),
        ("f-trunc", "transport_bottleneck", t.format(2, 30), t.format(3, 30), t.format(3, "00"),
         1, 1, 1, "ok"),  # truncated: end = the real stop time
    ]  # fmt: skip
    # every label of the run (faults and scenario events) is complete
    status = ch.query(
        f"SELECT label_status, count() FROM {DB}.fault_periods(run_id = '{RUN}', "
        "from = '2026-01-05 00:00:00', to = '2026-01-07 00:00:00') GROUP BY label_status"
    ).result_rows
    assert dict(status) == {"ok": len(loaded[1]) // 2}


def test_fault_periods_window_and_open_faults(ch, loaded) -> None:
    q = (
        f"SELECT fault_id FROM {DB}.fault_periods(run_id = {{r:String}}, "
        "from = '2026-01-06 02:50:00', to = '2026-01-06 03:00:00') "
        "WHERE type != 'scenario_event' ORDER BY fault_id"
    )
    assert [r[0] for r in ch.query(q, parameters={"r": RUN}).result_rows] == [
        "f-full",
        "f-sleep",
        "f-trunc",
    ]  # f-part ended at 02:45
    start = next(x for x in loaded[1] if x["fault_id"] == "f-trunc" and x["phase"] == "start")
    insert(ch, "ran_events_ingest", [dict(start, run_id="it-open")])
    row = ch.query(
        f"SELECT end_time, toString(planned_end), end_labels, label_status FROM "
        f"{DB}.fault_periods(run_id = 'it-open', from = '2026-01-06 00:00:00', "
        "to = '2026-01-07 00:00:00')"
    ).result_rows
    assert row == [(None, "2026-01-06 03:30:00", 0, "open")]


def test_active_faults_match_the_labels_exactly(ch, loaded) -> None:
    n = ch.command(f"SELECT count() FROM {DB}.fault_label_mismatch(run_id = '{RUN}')")
    assert int(n) == 0
    covered = ch.command(
        f"SELECT count() FROM {DB}.pm_1m FINAL WHERE run_id = '{RUN}' AND notEmpty(active_faults)"
    )
    # f-part 25 min x (DU, CU) + f-full and f-sleep 60 x 2 + f-trunc 30 min (to the stop) x
    # (CU-UP + the gNB's 50 cells x (DU, CU))
    trunc = next(x for x in loaded[1] if x["fault_id"] == "f-trunc")
    assert len(trunc["target_dns"]) == 1 + 50 * 2
    assert int(covered) == 25 * 2 + 2 * 60 * 2 + 30 * (1 + 50 * 2)


def test_label_check_reports_both_directions(ch, loaded) -> None:
    rops, labels = loaded
    run = "it-fault-neg"
    part = [dict(x, run_id=run) for x in labels if x["fault_id"] == "f-part"]
    du = copy.deepcopy(recs(rops, "NRCellDU", cell_id="gnb1001-c005"))
    cu = copy.deepcopy(recs(rops, "NRCellCU", cell_id="gnb1001-c005"))
    assert set(part[0]["target_dns"]) == {du[0]["meas_obj_ldn"], cu[0]["meas_obj_ldn"]}
    for r in du + cu:
        r["run_id"] = run
    du[25]["active_faults"] = []  # 02:25, inside the fault
    cu[50]["active_faults"] = ["f-part"]  # 02:50, after its end
    insert(ch, "pm_ingest", du + cu)
    insert(ch, "ran_events_ingest", part)
    rows = ch.query(
        f"SELECT meas_obj_ldn, toString(begin_time), fault_id, problem FROM "
        f"{DB}.fault_label_mismatch(run_id = '{run}') ORDER BY problem"
    ).result_rows
    assert rows == [
        (du[0]["meas_obj_ldn"], "2026-01-06 02:25:00", "f-part", "missing_in_pm"),
        (cu[0]["meas_obj_ldn"], "2026-01-06 02:50:00", "f-part", "not_in_labels"),
    ]


def test_bad_event_records_go_to_the_error_table(ch, loaded) -> None:
    insert(ch, "ran_events_ingest", [{"run_id": "it-bad-ev", "fault_id": "x", "phase": "mid"}])
    rows = ch.query(
        f"SELECT stage, run_id FROM {DB}.pm_kafka_errors WHERE error LIKE 'not a valid event%'"
    ).result_rows
    assert rows == [("parse", "it-bad-ev")]
    assert int(ch.command(f"SELECT count() FROM {DB}.ran_events WHERE run_id = 'it-bad-ev'")) == 0


# --- KPIs ----------------------------------------------------------------------------------


def test_dl_delay_du_and_high_load_ratio_match_hand_per_cell(ch, loaded) -> None:
    """Every 15-min bucket and the hour, for a busy cell, the partial outage cell (computed from
    the available minutes only) and the whole-hour outage cell (NULL, never 0 or NaN)."""
    rops = loaded[0]
    cells = sorted({r["cell_id"] for r in recs(rops[:1], "NRCellDU")})
    busy = max(cells, key=lambda c: hand_high_load(recs(rops, "NRCellDU", cell_id=c)) or 0)
    assert hand_high_load(recs(rops, "NRCellDU", cell_id=busy)) > 0
    for cell in (busy, "gnb1001-c005", "gnb1001-c006"):
        du = recs(rops, "NRCellDU", cell_id=cell)
        for view, size in (("kpi_15m", 15), ("kpi_1h", 60)):
            got = kpi_rows(ch, view, "cell_id", cell, "dl_delay_du, high_load_ratio, du_rops")
            assert len(got) == 60 // size
            for k, (_, delay, high, du_rops) in enumerate(got):
                part = du[k * size : (k + 1) * size]
                assert du_rops == size
                assert same(delay, hand_dl_delay_du(part)), (cell, view, k)
                assert same(high, hand_high_load(part)), (cell, view, k)
    # the outage hours: f-full NULL; f-part from the 35 available minutes only
    full = kpi_rows(ch, "kpi_1h", "cell_id", "gnb1001-c006", "dl_delay_du, high_load_ratio")
    assert full[0][1:] == (None, None)
    du = recs(rops, "NRCellDU", cell_id="gnb1001-c005")
    avail = du[:20] + du[45:]
    assert all(r["measurements"]["TB.TotNbrDl"] == 0 for r in du[20:45])
    part = kpi_rows(ch, "kpi_1h", "cell_id", "gnb1001-c005", "dl_delay_du, high_load_ratio")
    assert same(part[0][1], hand_dl_delay_du(avail)) and part[0][1] > 0
    assert same(part[0][2], hand_high_load(avail))


def test_gnb_kpis_match_hand(ch, loaded) -> None:
    """integrated_dl_delay and data_energy_efficiency per gNB, 15 min and 1 h. gNB 1001 holds
    the two outage cells (their outage minutes carry no TBs), gNB 1002 the truncated transport
    fault."""
    rops = loaded[0]
    for gnb in (1001, 1002, 1003):
        cuup = recs(rops, "GNBCUUPFunction", gnb_id=gnb)
        du = recs(rops, "NRCellDU", gnb_id=gnb)
        cu = recs(rops, "NRCellCU", gnb_id=gnb)
        pee = recs(rops, "PEE", gnb_id=gnb)
        cells = len(du) // 60
        for view, size in (("kpi_gnb_15m", 15), ("kpi_gnb_1h", 60)):
            got = kpi_rows(ch, view, "gnb_id", gnb, GNB_COLS)
            assert len(got) == 60 // size
            for k, (_, delay, ee, *n) in enumerate(got):
                sl = slice(k * size, (k + 1) * size)
                assert n == [cells * size, cells * size, size, size]
                du_k, cu_k = in_window(du, cuup[sl]), in_window(cu, cuup[sl])
                assert same(delay, hand_integrated(cuup[sl], du_k)), (gnb, view, k)
                assert same(ee, hand_ee(cu_k, pee[sl])), (gnb, view, k)


def in_window(records: list[dict], window: list[dict]) -> list[dict]:
    """The records whose ROP is one of the window's ROPs."""
    times = {x["begin_time"] for x in window}
    return [r for r in records if r["begin_time"] in times]


def test_integrated_delay_is_null_without_sdus(ch, loaded) -> None:
    """A gNB hour without PDCP SDUs: the CU-UP part is undefined, so the KPI is NULL."""
    rops = loaded[0]
    run = "it-gnb-null"
    batch = []
    for rop in rops:
        for r in rop:
            if r["gnb_id"] != 1003 or r["meas_obj_class"] not in ("GNBCUUPFunction", "NRCellDU"):
                continue
            r = dict(copy.deepcopy(r), run_id=run)
            if r["meas_obj_class"] == "GNBCUUPFunction":
                r["vendor_ext"]["VS.PdcpSduNbrDl"] = 0
                r["measurements"] = {}
            batch.append(r)
    insert(ch, "pm_ingest", batch)
    got = ch.query(
        f"SELECT integrated_dl_delay, cuup_rops FROM {DB}.kpi_gnb_1h(run_id = '{run}', "
        f"from = '{HOUR['from']}', to = '{HOUR['to']}')"
    ).result_rows
    assert got == [(None, 60)]


def test_high_load_ratio_for_a_sleeping_cell(ch, loaded) -> None:
    """A sleeping cell stays on at the 5 % idle floor (RRU.PrbDl = 5.0 every minute, cell
    available). Its one-second samples jitter around 5 %, so a few seconds reach the [10, 20)
    bin: the denominator (samples >= PRBTH2 = 10 %) is small but not 0 and the KPI is 0.0.
    With every sample below PRBTH2 (same records, all 60 samples in [0, 10)) the denominator is
    0 and the KPI is NULL, not 0 and not NaN."""
    du = recs(loaded[0], "NRCellDU", cell_id="gnb1003-c010")
    assert all(r["measurements"]["RRU.PrbDl"] == 5.0 for r in du)
    assert all(r["measurements"]["CellAvailNRCellDU"] == 100 for r in du)
    dists = [r["measurements"]["RRU.PrbTotDlDist"] for r in du]
    assert all(sum(d[2:]) == 0 for d in dists)  # nothing at 20 % or more
    for view, size in (("kpi_15m", 15), ("kpi_1h", 60)):
        rows = kpi_rows(ch, view, "cell_id", "gnb1003-c010", "high_load_ratio")
        for k, (_, high) in enumerate(rows):
            effective = sum(d[1] for d in dists[k * size : (k + 1) * size])
            assert high == (0.0 if effective else None), (view, k, effective)
    run = "it-sleep-floor"
    floor = copy.deepcopy(du)
    for r in floor:
        r["run_id"] = run
        r["measurements"]["RRU.PrbTotDlDist"] = [60] + [0] * 9
    insert(ch, "pm_ingest", floor)
    got = ch.query(
        f"SELECT high_load_ratio, cell_availability FROM {DB}.kpi_1h(run_id = '{run}', "
        f"from = '{HOUR['from']}', to = '{HOUR['to']}')"
    ).result_rows
    assert got == [(None, 100.0)]


def test_one_cell_views_equal_the_all_cell_views(ch, loaded) -> None:
    """kpi_cell_* (filtered on the cell's DU and CU DNs) returns exactly the kpi_* row of the
    cell, for a normal cell and the two outage cells."""
    rops = loaded[0]
    for cell in ("gnb1001-c001", "gnb1001-c005", "gnb1001-c006"):
        du = recs(rops[:1], "NRCellDU", cell_id=cell)[0]["meas_obj_ldn"]
        cu = recs(rops[:1], "NRCellCU", cell_id=cell)[0]["meas_obj_ldn"]
        for suffix in ("15m", "1h"):
            args = f"run_id = '{RUN}', from = '{HOUR['from']}', to = '{HOUR['to']}'"
            full = ch.query(
                f"SELECT * FROM {DB}.kpi_{suffix}({args}) WHERE cell_id = {{c:String}} "
                "ORDER BY bucket_start",
                parameters={"c": cell},
            ).result_rows
            one = ch.query(
                f"SELECT * FROM {DB}.kpi_cell_{suffix}({args}, du_ldn = {{d:String}}, "
                "cu_ldn = {u:String}) ORDER BY bucket_start",
                parameters={"d": du, "u": cu},
            ).result_rows
            assert len(full) == 60 // (15 if suffix == "15m" else 60)
            assert repr(one) == repr(full), (cell, suffix)  # repr: NULL and NaN compare as text
