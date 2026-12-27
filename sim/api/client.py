"""Tiny HTTP client for the control API (stdlib only; used by the Makefile via kubectl exec).

python -m sim.api.client status
python -m sim.api.client start --run-id scn1-90d --mode accelerated --speed max --days 90
python -m sim.api.client start --run-id r-replay --speed max --days 14 --seed 42 --replay - < LOG
python -m sim.api.client speed 1440 | stop | seed 7 | run_id live
python -m sim.api.client wait --timeout 7200      # until the run is no longer active
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def call(base: str, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        print(err.read().decode(), file=sys.stderr)
        raise SystemExit(1) from None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sim.api.client")
    p.add_argument("--url", default="http://localhost:8000")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("start")
    s.add_argument("--run-id")
    s.add_argument("--mode", default="accelerated")
    s.add_argument("--speed")
    s.add_argument("--days", type=int)
    s.add_argument("--seed", type=int)
    s.add_argument("--replay", help="action log (JSON lines; '-' = stdin) to apply again")
    sub.add_parser("stop")
    sp = sub.add_parser("speed")
    sp.add_argument("speed")
    sd = sub.add_parser("seed")
    sd.add_argument("seed", type=int)
    ri = sub.add_parser("run_id")
    ri.add_argument("run_id")
    w = sub.add_parser("wait")
    w.add_argument("--timeout", type=float, default=7200)
    a = p.parse_args(argv)
    if a.cmd == "status":
        out = call(a.url, "GET", "/v1/status")
    elif a.cmd == "start":
        body = {
            k: v for k, v in vars(a).items() if k in ("run_id", "mode", "speed", "days", "seed")
        }
        body = {k: v for k, v in body.items() if v is not None}
        if a.replay:
            text = sys.stdin.read() if a.replay == "-" else Path(a.replay).read_text("utf-8")
            body["replay"] = [json.loads(x) for x in text.splitlines() if x.strip()]
        out = call(a.url, "POST", "/v1/start", body)
    elif a.cmd == "stop":
        out = call(a.url, "POST", "/v1/stop")
    elif a.cmd in ("speed", "seed", "run_id"):
        out = call(a.url, "PUT", f"/v1/{a.cmd}", {a.cmd: getattr(a, a.cmd)})
    else:  # wait
        deadline = time.monotonic() + a.timeout
        while True:
            out = call(a.url, "GET", "/v1/status")
            if out["state"] not in ("running", "stopping"):
                break
            if time.monotonic() > deadline:
                print(json.dumps(out), file=sys.stderr)
                return 1
            time.sleep(10)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
