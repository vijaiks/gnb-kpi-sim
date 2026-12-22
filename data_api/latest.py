"""Newest PM record per managed object, from the simulator's Redis cache (pm:latest:{dn}).

The simulator writes these keys in paced runs only (realtime, or accelerated with a speed),
with a TTL of a few ROPs, so a stopped or unpaced run has none.
"""

from __future__ import annotations

import json
from typing import Any

LABEL_FIELDS = ("active_faults",)  # labels: never served to rApps
CHUNK = 500


def strip_labels(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k not in LABEL_FIELDS}


class LatestReader:
    def __init__(self, client: Any, key_format: str) -> None:
        if "{meas_obj_ldn}" not in key_format:
            raise ValueError("key format must contain {meas_obj_ldn}")
        self._r = client
        self._fmt = key_format

    def records(self, dn: str | None = None) -> list[dict[str, Any]]:
        """Every cached record (or the one of `dn`), labels removed, sorted by DN."""
        if dn is not None:
            keys = [self._fmt.format(meas_obj_ldn=dn)]
        else:
            keys = sorted(self._r.scan_iter(match=self._fmt.format(meas_obj_ldn="*"), count=1000))
        out = []
        for i in range(0, len(keys), CHUNK):
            for raw in self._r.mget(keys[i : i + CHUNK]):
                if raw:  # expired between SCAN and MGET
                    out.append(strip_labels(json.loads(raw)))
        return sorted(out, key=lambda r: r["meas_obj_ldn"])
