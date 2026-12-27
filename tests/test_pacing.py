from datetime import UTC, datetime

import pytest

from sim.pacing import Pacer, parse_speed, speed_label


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_parse_speed() -> None:
    assert parse_speed("max") is None and parse_speed(None) is None
    assert parse_speed("1440") == 1440.0 and speed_label(1440.0) == "1440"
    for bad in ("0", "-1", "fast"):
        with pytest.raises(ValueError):
            parse_speed(bad)


def test_accelerated_schedule_and_speed_change() -> None:
    mono = Clock()
    p = Pacer("accelerated", 60.0, 60, monotonic=mono)  # 1 ROP per second
    begin = datetime(2026, 1, 5, 8, tzinfo=UTC)
    assert p.seconds_until_due(0, begin) == pytest.approx(1.0)
    assert p.seconds_until_due(9, begin) == pytest.approx(10.0)
    mono.t += 10
    p.set_speed(600.0, current_rop=10)  # 0.1 s per ROP from here
    assert p.seconds_until_due(10, begin) == pytest.approx(0.1)
    assert p.seconds_until_due(19, begin) == pytest.approx(1.0)


def test_max_and_backfill_never_wait() -> None:
    begin = datetime(2026, 1, 5, 8, tzinfo=UTC)
    assert not Pacer("accelerated", None, 60).paced
    assert Pacer("backfill", 1440.0, 60).seconds_until_due(5, begin) == 0.0


def test_realtime_emits_when_the_minute_ends() -> None:
    begin = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    wall = Clock(begin.timestamp() + 15)
    p = Pacer("realtime", None, 60, wall=wall)
    assert p.paced and p.speed == 1.0
    assert p.seconds_until_due(0, begin) == pytest.approx(45.0)
    with pytest.raises(ValueError, match="accelerated"):
        p.set_speed(10.0, 0)


def test_reanchor_shifts_an_accelerated_run_after_a_stall() -> None:
    mono = Clock()
    p = Pacer("accelerated", 60.0, 60, monotonic=mono)  # 1 ROP per second
    begin = datetime(2026, 1, 5, 8, tzinfo=UTC)
    assert p.seconds_until_due(0, begin) == pytest.approx(1.0)
    mono.t += 10  # a recompute stalled the run while ROP 3 was due
    assert p.seconds_until_due(3, begin) < 0  # without re-anchoring: a catch-up burst
    p.reanchor(3)
    assert p.seconds_until_due(3, begin) == pytest.approx(1.0)
    assert p.seconds_until_due(5, begin) == pytest.approx(3.0)
    for other in (Pacer("backfill", None, 60), Pacer("accelerated", None, 60)):
        other.reanchor(3)
        assert other.seconds_until_due(3, begin) == 0.0
