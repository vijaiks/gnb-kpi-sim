"""Scoring of the sleeping-cell rApp (scoring/sleeping_cell.py): matching, levels, delays,
and reading a run through the data API (faked with an httpx mock transport)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from rapps.common.client import DataApiClient
from scoring.sleeping_cell import (
    Alert,
    EvaluationClient,
    Fault,
    load,
    load_masks,
    main,
    markdown,
    score,
    stats,
)

T0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)


def at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


def episode(ep: str, dn: str, start: int, conf: str, cleared: int | None) -> list[Alert]:
    out = [Alert("sleeping_cell.detected", dn, ep, at(start), at(start + 4), conf)]
    if cleared is not None:
        out.append(Alert("sleeping_cell.cleared", dn, ep, at(start), at(cleared), conf))
    return out


FAULTS = [
    Fault("f1", "dn1", at(100), at(160)),  # confirmed, then a suspected duplicate
    Fault("f2", "dn2", at(200), at(230)),  # suspected only, never cleared
    Fault("f3", "dn3", at(300), at(330)),  # missed
]
ALERTS = [
    *episode("e1", "dn1", 102, "confirmed", 120),  # detected 106 (delay 6)
    *episode("e2", "dn1", 125, "suspected", 162),  # detected 129, cleared 162 (+2)
    *episode("e3", "dn2", 210, "suspected", None),  # detected 214 (delay 14)
    *episode("e4", "dn1", 500, "suspected", 520),  # false alarm (after f1)
    *episode("e5", "dn3", 400, "confirmed", 410),  # false alarm (other time)
    *episode("e6", "dn9", 100, "suspected", 110),  # false alarm (other cell)
]


@pytest.fixture
def report():
    return score("r1", "development", FAULTS, ALERTS, cells=10, days=2)


def test_levels_count_true_false_duplicates(report) -> None:
    lv = {s.level: s for s in report.levels}
    c, s, a = lv["confirmed"], lv["suspected"], lv["any"]
    assert (c.alerts, c.true_alerts, c.false_alarms, c.duplicates, c.detected) == (2, 1, 1, 0, 1)
    assert (s.alerts, s.true_alerts, s.false_alarms, s.duplicates, s.detected) == (4, 2, 2, 0, 2)
    assert (a.alerts, a.true_alerts, a.false_alarms, a.duplicates, a.detected) == (6, 3, 3, 1, 2)
    assert a.precision == 0.5 and a.recall == round(2 / 3, 4)
    assert a.f1 == round(2 * 0.5 * (2 / 3) / (0.5 + 2 / 3), 4)
    assert a.false_alarms_per_1000_cell_days == 150.0  # 3 / 20 cell-days
    assert a.missed == ["f3"] and c.missed == ["f2", "f3"]


def test_detection_and_clearing_delays(report) -> None:
    lv = {s.level: s for s in report.levels}
    assert lv["confirmed"].detection_delay_min == {"n": 1, "median": 6.0, "p90": 6.0, "max": 6.0}
    assert lv["confirmed"].clearing_delay_min["median"] == -40.0  # e1 cleared at 120, end 160
    # suspected: f1 first seen at 129 (delay 29), f2 at 214 (delay 14)
    assert lv["suspected"].detection_delay_min["max"] == 29.0
    assert lv["suspected"].detection_delay_min["median"] == 21.5
    # any: f1 by e1 (6), f2 by e3 (14); clearing uses the last true episode (e2: +2)
    assert lv["any"].detection_delay_min["median"] == 10.0
    assert lv["any"].clearing_delay_min == {"n": 1, "median": 2.0, "p90": 2.0, "max": 2.0}
    assert lv["any"].not_cleared == 1  # f2's episode is still open at run end


def test_stats_and_empty_inputs() -> None:
    assert stats([]) == {"n": 0, "median": None, "p90": None, "max": None}
    assert stats(list(range(11))) == {"n": 11, "median": 5.0, "p90": 9.0, "max": 10.0}
    r = score("r1", "blind", [], [], cells=1, days=1)
    assert all(s.precision is None and s.recall is None for s in r.levels)
    assert "| any | 0 |" in markdown(r)


def test_markdown_has_both_tables(report) -> None:
    md = markdown(report)
    assert "r1 (development)" in md
    assert "| confirmed | 6 / 6 / 6 | -40 / -40 / -40 | 0 |" in md
    assert "Missed by every alert: f3." in md


# -- reading a run through the data API ----------------------------------------------------
def api_record(a: Alert, i: int, version: str = "0.2.1") -> dict:
    return {
        "record_type": "alert",
        "rapp_version": version,
        "action_id": f"id{i}",
        "action_type": a.action_type,
        "target_dn": a.dn,
        "episode_id": a.episode_id,
        "episode_start": a.episode_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_time": a.data_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "confidence": a.confidence,
    }


def control_result(dn: str, kind: str, minute: int, i: int) -> dict:
    return {
        "record_type": "control_result",
        "action_id": f"c{i}",
        "action_type": kind,
        "target_dn": dn,
        "status": "applied",
        "effective_rop": at(minute).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def fake_api(days: int = 40, mixed: bool = False, results: list | None = None):
    seen: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
        seen.append((req.url.path, q))
        if req.url.path == "/v1/runs":
            run = {"run_id": "r1", "start_utc": "2026-01-05T08:00:00Z", "days": days}
            return httpx.Response(200, json={"items": [run], "next_page_token": None})
        if req.url.path == "/v1/topology":
            items = [{"dn": f"dn{i}"} for i in range(1, 4)]
            return httpx.Response(200, json={"items": items, "next_page_token": None})
        if req.url.path == "/v1/faults":
            f = {
                "fault_id": "f1",
                "target_dns": ["dn1", "cu-dn1"],
                "start_time": "2026-01-05T09:40:00Z",
                "planned_end": "2026-01-05T10:40:00Z",
                "end_time": None,
                "label_status": "open",
            }
            # a fault overlapping two windows is returned by both
            return httpx.Response(200, json={"items": [f], "next_page_token": None})
        if req.url.path == "/v1/actions" and q.get("record_type") == "control_result":
            first = q["from"] == "2026-01-05T08:00:00Z"
            items = (results or []) if first else []
            return httpx.Response(200, json={"items": items, "next_page_token": None})
        if req.url.path == "/v1/actions":
            first = q["from"] == "2026-01-05T08:00:00Z"
            items = [api_record(a, i) for i, a in enumerate(ALERTS[:2])] if first else []
            if first and mixed:
                items.append(api_record(ALERTS[0], 99, "0.2.0"))
            if "rapp_version" in q:
                items = [r for r in items if r["rapp_version"] == q["rapp_version"]]
            return httpx.Response(200, json={"items": items, "next_page_token": None})
        return httpx.Response(404, json={"type": "x:not-found"})

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t"), seen


def test_load_reads_windows_of_31_days_and_dedups() -> None:
    http, seen = fake_api(days=40)
    faults, alerts, cells, days, version = load(EvaluationClient(http=http), "r1")
    assert version == "0.2.1"
    assert cells == 3 and days == 40.0
    assert faults == [Fault("f1", "dn1", at(100), at(160))]  # only its NRCellDU, once
    assert len(alerts) == 2
    windows = [(q["from"], q["to"]) for p, q in seen if p == "/v1/faults"]
    assert windows == [
        ("2026-01-05T08:00:00Z", "2026-02-05T08:00:00Z"),
        ("2026-02-05T08:00:00Z", "2026-02-14T08:00:00Z"),
    ]
    assert all(q["type"] == "sleeping_cell" for p, q in seen if p == "/v1/faults")
    assert all(
        q["rapp_id"] == "sleeping-cell"
        for p, q in seen
        if p == "/v1/actions" and q["record_type"] == "alert"
    )


def test_rapp_client_still_refuses_the_labels() -> None:
    http, _ = fake_api()
    with pytest.raises(ValueError):
        DataApiClient(http=http)._get("/v1/faults")
    assert not hasattr(DataApiClient, "faults")


def test_main_prints_the_report(monkeypatch, capsys, tmp_path) -> None:
    http, _ = fake_api(days=1)
    monkeypatch.setattr(
        "scoring.sleeping_cell.EvaluationClient",
        lambda api: EvaluationClient(http=http),
    )
    out = tmp_path / "score.json"
    assert main(["--run-id", "r1", "--label", "blind", "--json", str(out)]) == 0
    assert "r1 (blind, rApp 0.2.1)" in capsys.readouterr().out
    assert '"level": "any"' in out.read_text()


def test_several_rapp_versions_need_a_choice() -> None:
    http, _ = fake_api(days=1, mixed=True)
    with pytest.raises(SystemExit, match="0.2.0, 0.2.1"):
        load(EvaluationClient(http=http), "r1")
    http, seen = fake_api(days=1, mixed=True)
    _, alerts, _, _, version = load(EvaluationClient(http=http), "r1", "0.2.0")
    assert version == "0.2.0" and len(alerts) == 1
    assert all(q["rapp_version"] == "0.2.0" for p, q in seen if p == "/v1/actions")


# -- energy-saving sleep masks (P4.5) -------------------------------------------------------
def test_masked_faults_and_alerts_are_not_scored() -> None:
    masks = {
        "dn1": [(at(90), at(104))],  # f1 starts asleep: scored from minute 104
        "dn3": [(at(290), at(340))],  # f3 asleep throughout: not counted
        "dn9": [(at(0), at(200))],  # e6's false alarm is on a sleeping cell: ignored
    }
    r = score("r1", "development", FAULTS, ALERTS, cells=10, days=2, masks=masks)
    lv = {s.level: s for s in r.levels}
    assert r.masked_faults == 1 and r.masked_alerts == 1
    assert lv["any"].faults == 2 and lv["any"].missed == []
    assert lv["any"].false_alarms == 2  # e4, e5
    assert lv["confirmed"].detection_delay_min["max"] == 2.0  # 106 - 104
    assert "Not scored (energy-saving sleep): 1 faults" in markdown(r)


def test_without_masks_nothing_changes(report) -> None:
    again = score("r1", "development", FAULTS, ALERTS, cells=10, days=2, masks={})
    assert again == report and report.masked_faults == report.masked_alerts == 0


def test_load_masks_pairs_sleep_and_wake() -> None:
    results = [
        control_result("dn1", "cell_sleep", 90, 1),
        control_result("dn1", "cell_wake", 110, 2),
        control_result("dn1", "cell_wake", 110, 2),  # repeated record: once
        control_result("dn2", "cell_sleep", 1000, 3),  # asleep at the run end
        {**control_result("dn3", "cell_sleep", 5, 4), "status": "rejected"},
    ]
    http, seen = fake_api(days=1, results=results)
    masks = load_masks(EvaluationClient(http=http), "r1")
    assert masks == {"dn1": [(at(90), at(110))], "dn2": [(at(1000), at(1440))]}
    assert all("rapp_id" not in q for p, q in seen if p == "/v1/actions")
