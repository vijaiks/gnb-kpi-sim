"""Sleeping-cell detector (rapps/sleeping_cell/detector.py) on synthetic minutes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from rapps.common import actions
from rapps.sleeping_cell.app import to_record
from rapps.sleeping_cell.detector import Cell, Detector, Event, Obs, Params, hour_of_week

from .conftest import REPO_ROOT

T0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)  # Monday
A, B, C = "gnb1001-c001", "gnb1001-c002", "gnb1001-c003"
CELLS = [
    Cell(cid, 1001, f"DU={cid}", f"CU={cid}", tuple(n for n in (A, B, C) if n != cid))
    for cid in (A, B, C)
]


def busy(ho_fail: float = 0.0) -> Obs:
    return Obs(avail=100.0, ue=3.0, rrc=4.0, ho_fail=ho_fail)


def silent(**kw) -> Obs:
    return Obs(**{"avail": 100.0, "ue": 0.0, "rrc": 0.0, "ho_fail": 0.0, **kw})


def run(det: Detector, start: datetime, n: int, a_obs, nbr_fail: float = 0.0) -> list[Event]:
    """n minutes from start; cell A gets a_obs(i), B and C are busy with nbr_fail each."""
    out = []
    for i in range(n):
        t = start + timedelta(minutes=i)
        o = {B: busy(nbr_fail), C: busy(nbr_fail)}
        a = a_obs(i)
        if a is not None:
            o[A] = a
        out += det.step(t, o)
    return out


def test_k_silent_minutes_open_an_episode_at_the_kth() -> None:
    det = Detector(CELLS)
    assert run(det, T0, 4, lambda i: silent()) == []
    ev = det.step(T0 + timedelta(minutes=4), {A: silent(), B: busy(), C: busy()})
    assert [(e.action_type, e.cell.cell_id, e.episode_start, e.data_time) for e in ev] == [
        ("sleeping_cell.detected", A, T0, T0 + timedelta(minutes=4))
    ]
    assert ev[0].confidence == "suspected"  # no baseline yet (first week)
    assert ev[0].evidence["silent_minutes"] == 5 and ev[0].evidence["baseline_windows"] == 0


def test_two_non_silent_minutes_clear_one_does_not() -> None:
    det = Detector(CELLS)
    pattern = ["s"] * 6 + ["b"] + ["s"] * 3 + ["b", "b"] + ["s"] * 2
    evs = run(det, T0, len(pattern), lambda i: silent() if pattern[i] == "s" else busy())
    assert [(e.action_type, e.data_time - T0) for e in evs] == [
        ("sleeping_cell.detected", timedelta(minutes=4)),
        ("sleeping_cell.cleared", timedelta(minutes=11)),
    ]
    cleared = evs[1]
    assert cleared.episode_start == T0 and cleared.evidence["silent_minutes"] == 9
    assert det.open_episodes() == {}  # the 2 silent minutes at the end are below K


def test_missing_minutes_change_nothing() -> None:
    det = Detector(CELLS)
    gaps = {2, 3}  # A's records are missing: the silent run continues after them
    evs = run(det, T0, 7, lambda i: None if i in gaps else silent())
    assert [(e.action_type, e.data_time - T0) for e in evs] == [
        ("sleeping_cell.detected", timedelta(minutes=6))
    ]
    half = Obs(avail=100.0, ue=0.0)  # DU only: not complete, so not silent either
    assert not half.silent and not half.complete


@pytest.mark.parametrize(
    "obs",
    [
        silent(avail=0.0),  # outage: the cell says it is down
        silent(avail=60.0),
        silent(es_sleep=60.0),  # planned energy-saving sleep (an action, not a fault)
        silent(ue=0.4),
        silent(rrc=1.0),
    ],
)
def test_not_silent(obs) -> None:
    assert not obs.silent
    assert run(Detector(CELLS), T0, 30, lambda i: obs) == []


def week_of_history(det: Detector, nbr_fail: float) -> datetime:
    """One week of A busy with neighbours failing nbr_fail per minute each; returns its end."""
    run(det, T0, 7 * 1440, lambda i: busy(), nbr_fail=nbr_fail)
    return T0 + timedelta(days=7)


def test_confirmed_when_neighbour_failures_exceed_the_baseline() -> None:
    det = Detector(CELLS)
    t = week_of_history(det, nbr_fail=0.2)  # 2 neighbours: 0.4 a minute, 2 per 5 minutes
    med, mad, n = det.baseline(A, t)
    assert (med, n) == (2.0, 12) and mad == 0.0  # one week of this hour, 12 windows
    # 2 neighbours x 1.0 failures a minute = 10 in 5 minutes > 2 + 3 * max(0, 1) = 5
    evs = run(det, t, 5, lambda i: silent(), nbr_fail=1.0)
    assert [e.confidence for e in evs] == ["confirmed"]
    ev = evs[0].evidence
    assert ev["nbr_ho_failures"] == 10.0 and ev["nbr_ho_failures_threshold"] == 5.0
    assert ev["nbr_ho_failures_baseline_median"] == 2.0 and ev["baseline_windows"] == 12


def test_suspected_when_neighbours_look_normal() -> None:
    det = Detector(CELLS)
    t = week_of_history(det, nbr_fail=0.2)
    evs = run(det, t, 5, lambda i: silent(), nbr_fail=0.2)  # 2 failures: the baseline
    assert [e.confidence for e in evs] == ["suspected"]


def test_threshold_is_strictly_above() -> None:
    det = Detector(CELLS)
    t = week_of_history(det, nbr_fail=0.2)
    evs = run(det, t, 5, lambda i: silent(), nbr_fail=0.5)  # 5 failures = threshold
    assert [e.confidence for e in evs] == ["suspected"]


def test_baseline_is_per_hour_of_week_and_only_from_before() -> None:
    det = Detector(CELLS)
    t = week_of_history(det, nbr_fail=0.2)
    assert det.baseline(A, t) is not None
    assert det.baseline(A, T0 + timedelta(days=7, hours=1))[2] == 12  # Monday 09:00
    # Monday 07:59 belongs to the run's last hour: only 11 windows end before it
    assert det.baseline(A, T0 + timedelta(days=6, hours=23, minutes=59)) is None
    # hour of week of T0 has only windows that end before T0 + 7 days
    assert det.baseline(A, T0) is None
    assert hour_of_week(T0) == 8 and hour_of_week(T0 + timedelta(days=1)) == 32


def test_history_keeps_history_weeks() -> None:
    det = Detector(CELLS, Params(history_weeks=1))
    run(det, T0, 14 * 1440, lambda i: busy(), nbr_fail=0.2)
    assert det.baseline(A, T0 + timedelta(days=14))[2] == 12  # not 24


def test_minutes_in_order_only() -> None:
    det = Detector(CELLS)
    det.step(T0, {})
    with pytest.raises(ValueError):
        det.step(T0, {})


@pytest.mark.parametrize("kw", [{"k": 7}, {"k": 0}, {"clear_after": 0}, {"mad_k": 0}])
def test_bad_params(kw) -> None:
    with pytest.raises(ValueError):
        Params(**kw)


def test_alert_record_matches_the_contract_sample() -> None:
    """Same inputs as schemas/samples/rapp-action.alert.sample.json: same ids, valid record."""
    sample = json.loads((REPO_ROOT / "schemas/samples/rapp-action.alert.sample.json").read_text())
    cell = Cell("gnb1001-c003", 1001, sample["target_dn"], "CU", ())
    ev = Event(
        "sleeping_cell.detected",
        cell,
        datetime(2026, 2, 13, 16, 59, tzinfo=UTC),
        datetime(2026, 2, 13, 17, 3, tzinfo=UTC),
        "confirmed",
        sample["evidence"],
    )
    rec = to_record("p4-90d", ev, sample["published_at"])
    assert rec == sample
    actions.Validator().check(rec)
    cleared = to_record("p4-90d", Event("sleeping_cell.cleared", cell, ev.episode_start,
                                        ev.data_time + timedelta(hours=10), "confirmed", {}),
                        sample["published_at"])  # fmt: skip
    actions.Validator().check(cleared)
    assert cleared["episode_id"] == rec["episode_id"] and cleared["action_id"] != rec["action_id"]
    assert cleared["recommended_action"] is None
