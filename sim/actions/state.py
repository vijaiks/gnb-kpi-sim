"""Energy-saving sleep state of every cell, in run minutes (ASSUMPTIONS.md A1).

A cell is asleep on [start, end) for each applied cell_sleep (start) and the cell_wake that ends
it (end; None while it is still asleep). The day masks the pipeline uses are derived from these
spans only, so a run that receives no action has no mask at all.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sim.faults.schedule import MINUTES_PER_DAY


@dataclass
class SleepSpan:
    start: int  # first run minute asleep
    end: int | None  # first run minute awake again; None = still asleep
    action_id: str  # the cell_sleep that opened it


class SleepState:
    def __init__(self, n_cells: int) -> None:
        self._spans: list[list[SleepSpan]] = [[] for _ in range(n_cells)]
        self._last_change: list[int | None] = [None] * n_cells

    def asleep(self, pos: int) -> bool:
        """Asleep from now on (the last span is open)."""
        spans = self._spans[pos]
        return bool(spans) and spans[-1].end is None

    def last_change(self, pos: int) -> int | None:
        return self._last_change[pos]

    def sleep(self, pos: int, minute: int, action_id: str) -> None:
        if self.asleep(pos):
            raise ValueError("already asleep")
        self._spans[pos].append(SleepSpan(minute, None, action_id))
        self._last_change[pos] = minute

    def wake(self, pos: int, minute: int) -> None:
        if not self.asleep(pos):
            raise ValueError("not asleep")
        self._spans[pos][-1].end = minute
        self._last_change[pos] = minute

    def spans(self, pos: int) -> tuple[SleepSpan, ...]:
        return tuple(self._spans[pos])

    def day_mask(self, day: int) -> np.ndarray | None:
        """(n_cells, 1440) bool: asleep in each minute of run day `day`; None if no cell is."""
        lo, hi = day * MINUTES_PER_DAY, (day + 1) * MINUTES_PER_DAY
        mask: np.ndarray | None = None
        for pos, spans in enumerate(self._spans):
            for s in spans:
                end = hi if s.end is None else s.end
                a, b = max(s.start, lo), min(end, hi)
                if a >= b:
                    continue
                if mask is None:
                    mask = np.zeros((len(self._spans), MINUTES_PER_DAY), dtype=bool)
                mask[pos, a - lo : b - lo] = True
        return mask
