"""Redis: latest PM record per DN, and the simulator status hash.

pm:latest:{meas_obj_ldn} holds the newest record (JSON) of each managed object with a TTL of
latest_ttl_rops x granularity seconds, so a stopped simulator's values expire on their own.
"""

from __future__ import annotations

import json
from typing import Any


def redis_client(url: str, password: str | None) -> Any:
    import redis

    return redis.Redis.from_url(url, password=password or None, decode_responses=True)


class LatestCache:
    def __init__(self, client: Any, key_format: str, ttl_s: int) -> None:
        if "{meas_obj_ldn}" not in key_format:
            raise ValueError("key format must contain {meas_obj_ldn}")
        self._r = client
        self._fmt = key_format
        self._ttl = ttl_s
        self.writes = 0

    def key(self, ldn: str) -> str:
        return self._fmt.format(meas_obj_ldn=ldn)

    def put(self, records: list[dict[str, Any]]) -> None:
        """One round trip for the whole ROP."""
        pipe = self._r.pipeline(transaction=False)
        for rec in records:
            pipe.set(
                self.key(rec["meas_obj_ldn"]), json.dumps(rec, separators=(",", ":")), ex=self._ttl
            )
        pipe.execute()
        self.writes += len(records)
