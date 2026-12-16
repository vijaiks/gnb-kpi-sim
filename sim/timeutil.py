"""Time-zone handling.

Zones are always loaded from the `tzdata` package (version pinned in uv.lock), never from the
host's /usr/share/zoneinfo, so DST rules - and therefore output - are identical on every machine.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import cache
from importlib import resources
from zoneinfo import ZoneInfo


@cache
def load_zone(name: str) -> ZoneInfo:
    """Return the ZoneInfo for `name` from the pinned tzdata package; ValueError if unknown."""
    parts = name.split("/")
    if not name or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid time zone name: {name!r}")
    ref = resources.files("tzdata.zoneinfo").joinpath(*parts)
    if not ref.is_file():
        raise ValueError(f"unknown time zone: {name!r}")
    with ref.open("rb") as fh:
        return ZoneInfo.from_file(fh, key=name)


UTC = load_zone("UTC")


def local_start_to_utc(start_local: datetime, zone_name: str) -> datetime:
    """Interpret a naive local wall-clock time in `zone_name` and return it as aware UTC."""
    if start_local.tzinfo is not None:
        raise ValueError("expected a naive local datetime")
    return start_local.replace(tzinfo=load_zone(zone_name)).astimezone(UTC)


def minute_starts(start_utc: datetime, n_minutes: int) -> list[datetime]:
    """Aware UTC datetimes for each minute boundary [start, start + n_minutes)."""
    return [start_utc + timedelta(minutes=i) for i in range(n_minutes)]


def local_to_utc_strict(t: datetime, zone_name: str) -> datetime:
    """Aware UTC for `t`: an explicit offset is used as given; a naive time is read as local
    wall-clock time in `zone_name` and must map to exactly one instant (ValueError when it falls
    in a DST gap (nonexistent) or overlap (ambiguous))."""
    if t.tzinfo is not None:
        return t.astimezone(UTC)
    zone = load_zone(zone_name)
    first, second = t.replace(tzinfo=zone, fold=0), t.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        kind = "nonexistent" if round_trip != t else "ambiguous"
        raise ValueError(
            f"{t.isoformat()} is {kind} in {zone_name} (DST transition); "
            "give an explicit UTC offset"
        )
    return first.astimezone(UTC)
