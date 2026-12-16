"""When to publish the labels of ran.event.v1 (schemas/event-record.schema.json) during a run.

One start and one end label per fault and per scenario occurrence (stadium match, spillover),
keyed by fault_id. The run loop asks, before the ROP of every run minute, which labels are due:

- end labels of items whose end is this minute (started earlier in the run), then
- start labels of items active in this minute that have not started yet (normally their start
  minute; an occurrence that began before the run starts at minute 0, with its planned start).

When the run ends, `finish(stop_minute)` closes every started item: an item still running is
truncated, its end label carries the real stop time (run start + stop_minute) and
truncated = true; an item ending exactly at the stop minute ends normally.
Items that never started in the run get no labels.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sim.events.scenario import Occurrence, event_label
from sim.faults.labels import fault_label
from sim.faults.model import Fault
from sim.output.base import utc_now
from sim.pipeline import SimDay
from sim.topology.build import Topology


@dataclass(frozen=True)
class _Item:
    obj: Fault | Occurrence
    start_min: int
    end_min: int


class LabelTracker:
    def __init__(
        self,
        run_id: str,
        topo: Topology,
        run_start_utc: datetime,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._run_id = run_id
        self._topo = topo
        self._start = run_start_utc
        self._clock = clock
        self._pending: dict[str, _Item] = {}  # registered, not started
        self._open: dict[str, _Item] = {}  # started, not ended
        self._done: set[str] = set()  # ended (a carried-over fault is listed again next day)
        self.published = 0

    def add_day(self, day: SimDay) -> None:
        """Register the faults and occurrences active during the day (deduplicated by id)."""
        objs: list[Fault | Occurrence] = [*day.faults.faults, *day.crowd, *day.spill_events]
        for o in objs:
            key = o.fault_id if isinstance(o, Fault) else o.occurrence_id
            if key not in self._done and key not in self._open:
                self._pending.setdefault(key, _Item(o, o.start_min, o.end_min))

    def _label(self, item: _Item, phase: str, stop_min: int | None = None) -> dict[str, Any]:
        kw = {
            "run_id": self._run_id,
            "topo": self._topo,
            "run_start_utc": self._start,
            "published_at": self._clock(),
            "stop_min": stop_min,
        }
        if isinstance(item.obj, Fault):
            return fault_label(item.obj, phase, **kw)
        return event_label(item.obj, phase, **kw)

    def at(self, minute: int) -> list[dict[str, Any]]:
        """Labels due before the ROP of this run minute: ends first, then starts."""
        out = []
        for key in [k for k, it in self._open.items() if it.end_min == minute]:
            out.append(self._label(self._open.pop(key), "end"))
            self._done.add(key)
        for key in [k for k, it in self._pending.items() if it.start_min <= minute]:
            it = self._pending.pop(key)
            if minute < it.end_min:
                self._open[key] = it
                out.append(self._label(it, "start"))
            else:  # pragma: no cover - ended before this minute without being seen
                self._done.add(key)
        self.published += len(out)
        return out

    def finish(self, stop_minute: int) -> list[dict[str, Any]]:
        """End labels for every item still open when the run stops at this run minute."""
        out = []
        for key, it in self._open.items():
            truncated = it.end_min > stop_minute
            out.append(self._label(it, "end", stop_minute if truncated else None))
            self._done.add(key)
        self._open.clear()
        self.published += len(out)
        return out
