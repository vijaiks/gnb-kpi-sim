"""Energy-saving rApp policy (rapps/energy_saving/policy.py) on a small synthetic topology."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from rapps.energy_saving.app import to_record
from rapps.energy_saving.policy import Cell, Params, Policy

TZ = "America/Los_Angeles"
# 2026-01-06 09:00 UTC = 01:00 local (PST)
T1 = datetime(2026, 1, 6, 9, 0, tzinfo=UTC)
N78 = [f"c{i}" for i in range(1, 9)]


def ring(i: int) -> tuple[str, ...]:
    n = len(N78)
    return tuple(N78[(i + d) % n] for d in (1, -1, 2, -2)) + ("r1",)


CELLS = [Cell(c, 1, f"DU={c}", "n78_100", ring(i), TZ) for i, c in enumerate(N78)]
CELLS += [Cell("r1", 1, "DU=r1", "n28_20", ("c1", "c2"), TZ)]


SINR = {c: 12.0 for c in N78}


def rec(cell: str, t: datetime, prb: float, es: bool = False, avail: bool = True) -> dict:
    m = {
        "RRU.PrbUsedDl": 0.0 if es or not avail else prb * 2.73,
        "RRU.PrbAvailDl": 0 if es or not avail else 273,
        "CellAvailNRCellDU": 100 if avail else 0,
    }
    r = {"meas_obj_ldn": f"DU={cell}", "begin_time": t.isoformat(), "measurements": m}
    r["vendor_ext"] = {"VS.SinrAvgDb": SINR.get(cell, 8.0)}
    if es:
        r["vendor_ext"]["VS.EsSleepTime"] = 60
    return r


def feed(policy: Policy, start: datetime, minutes: int, prb: dict[str, float], **kw) -> list:
    """Minutes [start, start + minutes): every cell at its prb (default 8 %)."""
    out = []
    for k in range(minutes):
        t = start + timedelta(minutes=k)
        recs = [
            rec(c.cell_id, t, prb.get(c.cell_id, 8.0), es=policy.asleep(c.cell_id), **kw)
            for c in CELLS
        ]
        out += policy.step(t, recs)
    return out


def apply_all(policy: Policy, reqs: list) -> None:
    for r in reqs:
        rec_ = to_record("run", r, "2026-01-06T00:00:00.000Z")
        policy.on_sent(r, rec_["action_id"])
        policy.on_result(
            {
                **rec_,
                "record_type": "control_result",
                "status": "applied",
                "effective_rop": rec_["data_time"],
                "reject_reason": None,
            }
        )


def test_quiet_n78_cells_sleep_at_night_and_n28_never() -> None:
    p = Policy(CELLS, Params(max_share=0.5))
    reqs = feed(p, T1 - timedelta(minutes=15), 16, {})
    sleeps = [r for r in reqs if r.action_type == "cell_sleep"]
    assert sleeps and all(r.cell.carrier == "n78_100" for r in sleeps)
    assert len(sleeps) <= 4  # max_share 0.5 of 8 n78 cells
    assert all(r.data_time == T1 and r.reason == "night_low_load" for r in sleeps)
    assert all(r.evidence["absorbers"] >= 3 for r in sleeps)
    asleep = {r.cell.cell_id for r in sleeps}
    for r in sleeps:  # every sleeper keeps 3 awake n78 absorbers
        awake = [n for n in r.cell.neighbours if n in N78 and n not in asleep]
        assert len(awake) >= 3


@pytest.mark.parametrize(
    ("start", "prb", "params"),
    [
        (T1 + timedelta(hours=5), {}, Params()),  # 06:00 local: outside the sleep hours
        (T1 - timedelta(hours=2), {}, Params()),  # 23:00
        (T1, dict.fromkeys(N78, 20.0), Params()),  # own load too high
        (T1, {}, Params(plan_ceiling=8.5)),  # 8 % + a 0.75 pp share passes the planned ceiling
        (T1, {}, Params(carriers=("n41",))),  # no capacity carrier
    ],
)
def test_no_sleep(start: datetime, prb: dict, params: Params) -> None:
    p = Policy(CELLS, params)
    assert not feed(p, start - timedelta(minutes=15), 16, prb)


def test_no_sleep_where_the_neighbours_have_worse_radio(monkeypatch) -> None:
    monkeypatch.setitem(SINR, "c1", 16.0)  # 4 dB better than its neighbours
    p = Policy(CELLS, Params(max_share=1.0))
    sleeps = {r.cell.cell_id for r in feed(p, T1 - timedelta(minutes=15), 16, {})}
    assert "c1" not in sleeps and sleeps
    p = Policy(CELLS, Params(max_share=1.0, max_sinr_drop_db=5.0))
    assert "c1" in {r.cell.cell_id for r in feed(p, T1 - timedelta(minutes=15), 16, {})}


def test_a_worse_absorber_is_planned_with_more_prbs() -> None:
    from rapps.energy_saving.policy import capacity_ratio

    assert capacity_ratio(12.0, 12.0) == 1.0
    assert capacity_ratio(10.0, 6.0) == pytest.approx(1.49, abs=0.01)


def test_a_loaded_neighbour_wakes_its_sleeping_neighbours_at_once() -> None:
    p = Policy(CELLS, Params(max_share=0.25))
    apply_all(p, feed(p, T1 - timedelta(minutes=15), 16, {}))
    sleeping = p.sleeping()
    assert sleeping
    hot = next(n for n in p.absorbers[sleeping[0]] if n not in sleeping)
    reqs = feed(p, T1 + timedelta(minutes=3), 1, {hot: 65.0})
    woken = {r.cell.cell_id for r in reqs if r.action_type == "cell_wake"}
    assert sleeping[0] in woken
    assert all(r.reason == "neighbour_load_high" for r in reqs)
    assert all(r.evidence["neighbour_cell_id"] == hot for r in reqs)


def test_sleepers_wake_at_the_end_of_the_window() -> None:
    p = Policy(CELLS, Params(max_share=0.25))
    apply_all(p, feed(p, T1 - timedelta(minutes=15), 16, {}))
    n = len(p.sleeping())
    reqs = feed(p, T1 + timedelta(minutes=1), 5 * 60, {})  # until 06:00 local
    wakes = [r for r in reqs if r.action_type == "cell_wake"]
    assert len(wakes) == n and {r.reason for r in wakes} == {"window_end"}
    assert {r.data_time for r in wakes} == {T1 + timedelta(hours=5)}
    # a wake closes the episode its sleep opened
    assert all(r.episode_start == T1 for r in wakes)


def test_a_rejection_makes_the_rapp_wait() -> None:
    p = Policy(CELLS, Params(max_share=0.25))
    reqs = feed(p, T1 - timedelta(minutes=15), 16, {})
    r = reqs[0]
    rec_ = to_record("run", r, "x")
    p.on_sent(r, rec_["action_id"])
    p.on_result(
        {
            **rec_,
            "record_type": "control_result",
            "status": "rejected",
            "effective_rop": None,
            "reject_reason": "in_fault",
        }
    )
    later = feed(p, T1 + timedelta(minutes=1), 30, {})
    assert r.cell.cell_id not in {x.cell.cell_id for x in later}  # within the 60-minute backoff
    assert not p.asleep(r.cell.cell_id)


def test_pm_shows_a_sleep_before_its_result_arrives() -> None:
    p = Policy(CELLS, Params(max_share=0.25))
    reqs = feed(p, T1 - timedelta(minutes=15), 16, {})
    c = reqs[0].cell.cell_id
    t = T1 + timedelta(minutes=1)
    p.step(t, [rec(x.cell_id, t, 8.0, es=x.cell_id == c) for x in CELLS])
    assert p.asleep(c)


def test_records_with_labels_change_nothing() -> None:
    """The policy reads no label: a record's active_faults (never served) does not matter."""
    a, b = Policy(CELLS), Policy(CELLS)
    t0 = T1 - timedelta(minutes=15)
    out_a, out_b = [], []
    for k in range(16):
        t = t0 + timedelta(minutes=k)
        recs = [rec(c.cell_id, t, 8.0) for c in CELLS]
        out_a += a.step(t, recs)
        out_b += b.step(t, [{**r, "active_faults": ["f-1"]} for r in recs])
    assert [(r.cell.cell_id, r.action_type) for r in out_a] == [
        (r.cell.cell_id, r.action_type) for r in out_b
    ]


def test_requests_are_valid_control_records() -> None:
    from rapps.common.actions import Validator

    p = Policy(CELLS, Params(max_share=0.25))
    v = Validator()
    for r in feed(p, T1 - timedelta(minutes=15), 16, {}):
        v.check(to_record("run", r, "2026-01-06T09:00:00.123Z"))
