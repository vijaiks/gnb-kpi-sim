"""Pure functions for the diurnal profile and calendar, evaluated in LOCAL time."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import numpy as np

from sim.timeutil import load_zone

HOUR_CENTRES = np.arange(24, dtype=np.float64) + 0.5


@dataclass(frozen=True)
class TimeGrid:
    begin_utc: tuple[datetime, ...]  # aware UTC minute starts
    local_hour: np.ndarray  # fractional local hour of day at the minute start, [0, 24)
    weekend: np.ndarray  # bool: local Saturday/Sunday or a configured holiday

    def __len__(self) -> int:
        return len(self.begin_utc)


def time_grid(
    start_utc: datetime, n_minutes: int, zone_name: str, holidays: Iterable[date]
) -> TimeGrid:
    """Local hour and weekend flag for each minute [start_utc, start_utc + n_minutes)."""
    if start_utc.utcoffset() != timedelta(0):
        raise ValueError("start_utc must be an aware UTC datetime")
    tz = load_zone(zone_name)
    hol = set(holidays)
    begins = tuple(start_utc + timedelta(minutes=i) for i in range(n_minutes))
    hours = np.empty(n_minutes, dtype=np.float64)
    weekend = np.empty(n_minutes, dtype=bool)
    for i, t in enumerate(begins):
        loc = t.astimezone(tz)
        hours[i] = loc.hour + loc.minute / 60.0
        weekend[i] = loc.weekday() >= 5 or loc.date() in hol
    return TimeGrid(begin_utc=begins, local_hour=hours, weekend=weekend)


def profile_level(diurnal_profile: list[float], local_hour: np.ndarray) -> np.ndarray:
    """Linear interpolation of the 24 hourly values, each placed at the centre of its hour (k:30).

    Placing values at hour centres means hourly averages reproduce the configured values.
    Interpolation wraps around midnight (23:30 -> 00:30).
    """
    values = np.asarray(diurnal_profile, dtype=np.float64)
    return np.interp(local_hour, HOUR_CENTRES, values, period=24)


def day_factor(weekend: np.ndarray, weekend_factor: float) -> np.ndarray:
    """weekend_factor on local weekend days and holidays (holiday_treated_as = weekend), else 1."""
    return np.where(weekend, weekend_factor, 1.0)
