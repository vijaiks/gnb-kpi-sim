"""Closed-loop smoke for make e2e: one cell_sleep and one cell_wake through rapp.action.v1.

Runs inside the simulator pod while a paced (accelerated, with a speed) run is in progress:

    kubectl exec -i deploy/sim -- python - RUN_ID < closed-loop-smoke.py

It picks an n78 capacity cell (the energy-saving rApp's carriers) with no fault on the cell or
its gNB in the first FREE_MIN minutes of the run (default 180), from the run's own fault
schedule (same config and seed), so the sleep cannot be refused as in_fault. It sends a
cell_sleep for the newest published ROP, waits WAKE_AFTER ROPs (default 25; more than
actions.min_dwell_rops), sends a cell_wake, waits until it is decided, and prints one JSON line:
{"cell_id", "du_ldn", "sleep_action_id", "wake_action_id"}. The requests use the rApps' own
record builder and Kafka sink (schema headers from the registry). make e2e then checks the
control_results and VS.EsSleepTime in ClickHouse.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta

from rapps.common.actions import Validator, control, kafka_sink_from_env, now_ms
from rapps.energy_saving.policy import Params
from sim.config import parse_scenario, read_config
from sim.faults.schedule import FaultSchedule
from sim.pipeline import DayPipeline
from sim.run import with_seed
from sim.topology import build_topology

API = os.environ.get("SIM_API_URL", "http://localhost:8000")
FREE_MIN = int(os.environ.get("FREE_MIN", "180"))
WAKE_AFTER = int(os.environ.get("WAKE_AFTER", "25"))
TIMEOUT_S = int(os.environ.get("SMOKE_TIMEOUT", "600"))
RAPP_ID, RAPP_VERSION = "e2e-smoke", "1"


def status() -> dict:
    with urllib.request.urlopen(f"{API}/v1/status", timeout=10) as r:
        return json.load(r)


def wait_rops(run_id: str, n: int, deadline: float) -> int:
    """Wait until the run has published at least n ROPs; return the count."""
    while True:
        s = status()
        if s["run_id"] != run_id or s["state"] != "running":
            sys.exit(f"run {run_id} is not running: {s['run_id']} {s['state']} {s['error']}")
        if s["rops"] >= n:
            return s["rops"]
        if time.monotonic() > deadline:
            sys.exit(f"timeout waiting for ROP {n} (at {s['rops']})")
        time.sleep(0.5)


def main() -> None:
    run_id = sys.argv[1]
    deadline = time.monotonic() + TIMEOUT_S
    s = status()
    scn = with_seed(parse_scenario(read_config(os.environ["SIM_CONFIG"])), s["seed"])
    topo = build_topology(scn)
    start = DayPipeline(scn, topo).start_utc
    gran = timedelta(seconds=scn.pm.granularity_sec)
    busy = set()
    for f in FaultSchedule(scn, topo, start).faults_between(0, FREE_MIN):
        busy.update(f.cells)  # a transport_bottleneck lists every cell of its gNB
    carriers = Params().carriers
    cell = next(c for c in topo.cells if c.carrier in carriers and c.cell_id not in busy)

    validator, sink = Validator(), kafka_sink_from_env(lambda k, d: os.environ.get(k, d))

    def send(action_type: str, rops: int, episode_start: datetime | None) -> tuple[str, datetime]:
        data_time = start + (rops - 1) * gran  # the newest published ROP
        rec = control(
            rapp_id=RAPP_ID,
            rapp_version=RAPP_VERSION,
            run_id=run_id,
            action_type=action_type,
            target_dn=cell.du_ldn,
            cell_id=cell.cell_id,
            gnb_id=cell.gnb_id,
            episode_start=episode_start or data_time,
            data_time=data_time,
            reason="e2e_smoke",
            evidence={},
            published_at=now_ms(),
        )
        validator.check(rec)
        sink.write(rec)
        sink.close()  # flush: delivered now (the producer stays usable)
        return rec["action_id"], data_time

    r_sleep = wait_rops(run_id, 5, deadline)
    sleep_id, sleep_time = send("cell_sleep", r_sleep, None)
    r_wake = wait_rops(run_id, r_sleep + WAKE_AFTER, deadline)
    wake_id, _ = send("cell_wake", r_wake, sleep_time)
    wait_rops(run_id, r_wake + 5, deadline)
    print(
        json.dumps(
            {
                "cell_id": cell.cell_id,
                "du_ldn": cell.du_ldn,
                "sleep_action_id": sleep_id,
                "wake_action_id": wake_id,
            }
        )
    )


if __name__ == "__main__":
    main()
