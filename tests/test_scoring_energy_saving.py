"""Energy-saving scorer (scoring/energy_saving.py): criteria S1-S5 on synthetic aggregates."""

from __future__ import annotations

import pytest

from scoring.energy_saving import (
    CU_SUMS,
    Q_CU,
    Q_ENERGY,
    Q_PRB,
    Q_SLEEP,
    evaluate,
    load,
    markdown,
    tolerance_pp,
)


def cu_row(run: str, gnb: int, night: str, vol: float, **over: float) -> dict:
    r = {k: 0.0 for k in CU_SUMS}
    r.update(
        run_id=run,
        gnb_id=gnb,
        night=night,
        vol=vol,
        rrc_att=100_000,
        rrc_succ=99_700,
        ue_att=90_000,
        ue_succ=89_900,
        drb_att=95_000,
        drb_succ=94_900,
        ho_req=20_000,
        ho_succ=19_800,
    )
    r.update(over)
    return r


ENERGY = [
    {"run_id": "b", "gnb_id": 1, "night": "2026-01-05", "kwh": 500.0},
    {"run_id": "r", "gnb_id": 1, "night": "2026-01-05", "kwh": 450.0},
    {"run_id": "b", "gnb_id": 1, "night": "", "kwh": 500.0},
    {"run_id": "r", "gnb_id": 1, "night": "", "kwh": 500.0},
]
CU = [
    cu_row("b", 1, "2026-01-05", 1000.0),
    cu_row("r", 1, "2026-01-05", 999.5),
    cu_row("b", 1, "", 9000.0),
    cu_row("r", 1, "", 9000.0),
]
PRB = [
    {"cell_id": "a", "bucket": "2026-01-06 09:00:00", "util_run": 40.0, "util_base": 30.0},
    {"cell_id": "b", "bucket": "2026-01-06 09:00:00", "util_run": None, "util_base": 30.0},
]
SLEEP = [{"night": "2026-01-05", "sleep_minutes": 240, "cells": 2}]


def test_a_good_run_passes() -> None:
    r = evaluate("r", "b", "development", ENERGY, CU, PRB, SLEEP)
    assert r.energy_saved_pct_total == 5.0  # 50 of 1000 kWh
    assert r.nights[0]["energy_saved_pct"] == 10.0  # 50 of the night's 500
    assert r.nights[0]["sleep_minutes"] == 240
    assert r.volume_lost_pct_total == 0.005  # 0.5 of 10,000
    assert r.s2_pass and r.s3_pass and r.s4_pass and r.s5_pass and r.passed
    assert r.prb_max_run == 40.0 and r.prb_periods == 2
    md = markdown(r)
    assert "| S1 | Energy saved | 5.00 %" in md and "Overall: PASS" in md


def test_traffic_lost_above_the_limit_fails() -> None:
    cu = [*CU[:1], cu_row("r", 1, "2026-01-05", 980.0), *CU[2:]]  # 20 of 10,000 = 0.2 %
    r = evaluate("r", "b", "x", ENERGY, cu, PRB, SLEEP)
    assert not r.s2_pass and not r.passed and "**FAIL**" in markdown(r)


@pytest.mark.parametrize(
    ("util_run", "util_base", "violation"),
    [(70.0, 10.0, False), (70.5, 10.0, True), (80.0, 79.5, False), (81.0, 79.5, True)],
)
def test_neighbour_prb_ceiling(util_run: float, util_base: float, violation: bool) -> None:
    prb = [{"cell_id": "a", "bucket": "t", "util_run": util_run, "util_base": util_base}]
    r = evaluate("r", "b", "x", ENERGY, CU, prb, SLEEP)
    assert r.s3_pass is not violation


def test_tolerance_has_a_floor_and_grows_with_noise() -> None:
    assert tolerance_pp(99.5, 1e9, 99.5, 1e9) == 0.2
    small = tolerance_pp(99.0, 200, 99.0, 200)
    assert small > 0.2 and small == pytest.approx(3 * 100 * (0.99 * 0.01 * 2 / 200) ** 0.5)


def test_accessibility_change_beyond_tolerance_fails() -> None:
    cu = [*CU[:1], cu_row("r", 1, "2026-01-05", 1000.0, rrc_succ=99_000), *CU[2:]]
    r = evaluate("r", "b", "x", ENERGY, cu, PRB, SLEEP)
    assert not r.s4_pass and r.s5_pass
    (c,) = r.accessibility
    assert c.delta_pp == pytest.approx(-0.7 * 0.9989 * 0.9989, abs=1e-3) and not c.ok


def test_queries_filter_both_runs_and_the_window() -> None:
    for q in (Q_ENERGY, Q_CU, Q_PRB):
        assert "{run:String}" in q and "{base:String}" in q and "{from:String}" in q
    assert "{to:String}" in Q_SLEEP and "VS.EsSleepTime" in Q_SLEEP
    assert "a.carrier = s.carrier" in Q_PRB  # same-carrier neighbours only


def test_load_refuses_runs_that_do_not_start_together() -> None:
    def query(sql: str, params: dict) -> list[dict]:
        if "sim_runs" in sql:
            return [
                {"run_id": "r", "start_utc": "2026-01-05 08:00:00", "days": 14, "status": "x"},
                {"run_id": "b", "start_utc": "2026-01-06 08:00:00", "days": 90, "status": "x"},
            ]
        return []

    with pytest.raises(SystemExit, match="different times"):
        load(query, "r", "b")


def test_load_passes_the_run_span_and_time_zone() -> None:
    seen: list[dict] = []

    def query(sql: str, params: dict) -> list[dict]:
        seen.append(params)
        if "sim_runs" in sql:
            return [
                {"run_id": "r", "start_utc": "2026-01-05 08:00:00.000", "days": 14, "status": "x"},
                {"run_id": "b", "start_utc": "2026-01-05 08:00:00.000", "days": 90, "status": "x"},
            ]
        if "timezone" in sql:
            return [{"tz": "America/Los_Angeles"}]
        return []

    data = load(query, "r", "b")
    assert set(data) == {"energy", "cu", "prb", "sleep"}
    p = seen[-1]
    assert p["from"] == "2026-01-05T08:00:00" and p["to"] == "2026-01-19T08:00:00"
    assert p["tz"] == "America/Los_Angeles"
