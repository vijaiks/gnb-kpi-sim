"""Keyset pagination with an opaque page token, and the query-window rules.

A page token is base64url(JSON) of the last row's sort key and a fingerprint of the query
parameters (everything except page_token and limit), so a token only continues the query
that produced it. It is not signed: it holds no secret, and a forged key only moves the
start of a read-only query.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from data_api.problems import bad_request

MAX_LIMIT = 10_000
DEFAULT_LIMIT = 1_000
MAX_WINDOW = timedelta(days=31)
TOKEN_VERSION = 1


def fingerprint(params: dict[str, Any]) -> str:
    canon = json.dumps(
        {k: v for k, v in sorted(params.items()) if v is not None},
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def encode_token(params: dict[str, Any], key: list[Any]) -> str:
    raw = json.dumps(
        {"v": TOKEN_VERSION, "f": fingerprint(params), "k": key}, separators=(",", ":")
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_token(token: str | None, params: dict[str, Any], key_len: int) -> list[Any] | None:
    """The sort key after which the page starts, or None for the first page."""
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        d = json.loads(raw)
        ok = (
            isinstance(d, dict)
            and d.get("v") == TOKEN_VERSION
            and isinstance(d.get("k"), list)
            and len(d["k"]) == key_len
            and all(isinstance(x, str | int) for x in d["k"])
        )
    except (binascii.Error, ValueError, UnicodeDecodeError):
        ok = False
    if not ok:
        raise bad_request("invalid-page-token", "page_token is malformed")
    if d["f"] != fingerprint(params):
        raise bad_request(
            "invalid-page-token", "page_token belongs to a query with different parameters"
        )
    return d["k"]


def utc(dt: datetime, name: str) -> datetime:
    if dt.tzinfo is None:
        raise bad_request("invalid-time", f"{name} needs a time zone (e.g. 2026-01-05T08:00:00Z)")
    return dt.astimezone(UTC).replace(microsecond=0)


def window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """[from, to) in UTC; from < to and at most 31 days."""
    start, end = utc(start, "from"), utc(end, "to")
    if end <= start:
        raise bad_request("invalid-window", "to must be after from")
    if end - start > MAX_WINDOW:
        raise bad_request("window-too-large", f"the window is at most {MAX_WINDOW.days} days")
    return start, end


def as_utc(dt: datetime) -> datetime:
    """Aware UTC. A naive value is UTC already: clickhouse-connect returns UTC columns naive."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def ch_time(dt: datetime) -> str:
    """ClickHouse DateTime literal (UTC)."""
    return as_utc(dt).strftime("%Y-%m-%d %H:%M:%S")


def iso(dt: datetime | None) -> str | None:
    """ISO 8601 UTC with Z, as the record schemas use."""
    if dt is None:
        return None
    return as_utc(dt).isoformat().replace("+00:00", "Z")
