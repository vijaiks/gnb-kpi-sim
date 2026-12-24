"""When to emit each ROP: realtime, accelerated (speed factor) or max (no pacing).

- realtime: ROP i (begin_utc) is emitted at wall-clock begin_utc + granularity, as a gNB reports
  a granularity period when it ends. Speed cannot change.
- accelerated: one ROP every granularity / speed seconds of monotonic time. Changing the speed
  re-anchors the schedule at the current ROP, so the run continues smoothly.
- max: no waiting at all (Kafka backfills).
Pacing never changes the data: ROP contents depend only on seed and config.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Literal

Mode = Literal["realtime", "accelerated", "backfill"]


def parse_speed(value: str | float | None) -> float | None:
    """'max' / None -> None (no pacing); otherwise a positive speed factor."""
    if value is None or (isinstance(value, str) and value.strip().lower() == "max"):
        return None
    speed = float(value)
    if not speed > 0:
        raise ValueError(f"speed must be > 0 or 'max', got {value!r}")
    return speed


def speed_label(speed: float | None) -> str:
    return "max" if speed is None else f"{speed:g}"


class Pacer:
    def __init__(
        self,
        mode: Mode,
        speed: float | None,
        granularity_s: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if mode == "realtime":
            speed = 1.0
        elif mode == "backfill":
            speed = None
        self.mode: Mode = mode
        self._speed = speed
        self._gran = granularity_s
        self._mono = monotonic
        self._wall = wall
        self._lock = threading.Lock()
        self._anchor_t: float | None = None
        self._anchor_i = 0

    @property
    def speed(self) -> float | None:
        return self._speed

    @property
    def paced(self) -> bool:
        return self._speed is not None

    def set_speed(self, speed: float | None, current_rop: int) -> None:
        if self.mode != "accelerated":
            raise ValueError(f"speed can only change in accelerated mode (mode is {self.mode})")
        with self._lock:
            self._speed = speed
            self._anchor_t = self._mono()
            self._anchor_i = current_rop

    def reanchor(self, next_rop: int) -> None:
        """Accelerated runs: ROP next_rop is due one interval from now. After a stall (a day
        computed again for a control action) the run shifts in time instead of catching up
        in a burst; realtime runs keep the wall clock."""
        if self.mode != "accelerated" or self._speed is None:
            return
        with self._lock:
            self._anchor_t = self._mono()
            self._anchor_i = next_rop

    def seconds_until_due(self, rop: int, begin_utc: datetime) -> float:
        with self._lock:
            if self._speed is None:
                return 0.0
            if self.mode == "realtime":
                return begin_utc.timestamp() + self._gran - self._wall()
            if self._anchor_t is None:
                self._anchor_t, self._anchor_i = self._mono(), rop
            due = self._anchor_t + (rop - self._anchor_i + 1) * self._gran / self._speed
            return due - self._mono()

    def wait(self, rop: int, begin_utc: datetime, stop: threading.Event | None = None) -> bool:
        """Block until ROP `rop` is due. False if `stop` was set while waiting."""
        while True:
            left = self.seconds_until_due(rop, begin_utc)
            if left <= 0:
                return not (stop is not None and stop.is_set())
            step = min(left, 0.5)  # re-check: the speed may change while we wait
            if stop is not None:
                if stop.wait(step):
                    return False
            else:
                time.sleep(step)
