"""Energy-saving rApp: follow a paced run live and send cell_sleep / cell_wake requests.

    python -m rapps.energy_saving --api http://data-api.data.svc:8080 --run-id es-dev \
        --output kafka          # KAFKA_BOOTSTRAP_SERVERS, SCHEMA_REGISTRY_URL from the env

It polls the newest NRCellDU records of the run (/v1/pm/latest, Redis: the run must be paced)
and steps the policy (policy.py) once per new minute; minutes it did not see in time are
skipped, not replayed. Requests go to rapp.action.v1; the simulator applies each from its next
ROP and answers with a control_result, read back from /v1/actions. The rApp stops when the run
is no longer running and no new minute has come for --idle-s seconds.
Reads only the data API; never the fault labels.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from rapps.common import actions
from rapps.common.client import DataApiClient, parse_time
from rapps.energy_saving.policy import Cell, Params, Policy, Request

RAPP_ID = "energy-saving"
RAPP_VERSION = "0.1.0"
log = logging.getLogger("rapps.energy_saving")


def cells_from_topology(du_records: list[dict[str, Any]]) -> list[Cell]:
    missing = sorted(r["dn"] for r in du_records if not r.get("timezone") or not r.get("carrier"))
    if missing:
        raise RuntimeError(
            f"{len(missing)} cells have no timezone or carrier in /v1/topology (e.g. "
            f"{missing[0]}): republish the run's topology"
        )
    return [
        Cell(
            r["cell_id"],
            r["gnb_id"],
            r["dn"],
            r["carrier"],
            tuple(r["neighbour_cell_ids"]),
            r["timezone"],
        )
        for r in du_records
    ]


def to_record(run_id: str, req: Request, published_at: str) -> dict[str, Any]:
    return actions.control(
        rapp_id=RAPP_ID,
        rapp_version=RAPP_VERSION,
        run_id=run_id,
        action_type=req.action_type,
        target_dn=req.cell.du_dn,
        cell_id=req.cell.cell_id,
        gnb_id=req.cell.gnb_id,
        episode_start=req.episode_start,
        data_time=req.data_time,
        reason=req.reason,
        evidence=req.evidence,
        published_at=published_at,
    )


@dataclass
class Summary:
    run_id: str
    minutes: int = 0
    skipped: int = 0  # minutes never seen (the poll was late)
    requests: Counter = field(default_factory=Counter)  # (action_type, reason)
    results: Counter = field(default_factory=Counter)  # (action_type, status, reject_reason)
    seconds: float = 0.0


class Live:
    def __init__(
        self,
        client: DataApiClient,
        run_id: str,
        sink: actions.Sink,
        params: Params | None = None,
        validator: actions.Validator | None = None,
        clock: Callable[[], str] = actions.now_ms,
        wall: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client, self.run_id, self.sink = client, run_id, sink
        cells = cells_from_topology(client.topology(run_id, "NRCellDU"))
        if not cells:
            raise RuntimeError(f"run {run_id!r} has no cells in /v1/topology")
        self.policy = Policy(cells, params)
        self.n_cells = len(cells)
        self.validator = validator or actions.Validator()
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self.summary = Summary(run_id)
        self.last_t: datetime | None = None
        self._seen_results: set[str] = set()

    def poll_minute(self) -> bool:
        """Step the policy if a new complete minute is in /v1/pm/latest. True if it did."""
        recs = self.client.pm_latest(self.run_id, meas_obj_class="NRCellDU")
        times = {r["begin_time"] for r in recs}
        if len(recs) < self.n_cells or len(times) != 1:
            return False  # not every cell has its newest minute yet
        t = parse_time(times.pop())
        if self.last_t is not None and t <= self.last_t:
            return False
        if self.last_t is not None:
            self.summary.skipped += int((t - self.last_t) / timedelta(minutes=1)) - 1
        self.last_t = t
        self.summary.minutes += 1
        for req in self.policy.step(t, recs):
            rec = to_record(self.run_id, req, self.clock())
            self.validator.check(rec)
            self.sink.write(rec)
            self.policy.on_sent(req, rec["action_id"])
            self.summary.requests[(req.action_type, req.reason)] += 1
        return True

    def poll_results(self) -> None:
        if self.last_t is None:
            return
        for r in self.client.actions(
            self.run_id,
            self.last_t - timedelta(days=1),
            self.last_t + timedelta(minutes=1),
            rapp_id=RAPP_ID,
            rapp_version=RAPP_VERSION,
            record_type="control_result",
        ):
            if r["action_id"] in self._seen_results:
                continue
            self._seen_results.add(r["action_id"])
            self.summary.results[(r["action_type"], r["status"], r["reject_reason"])] += 1
            self.policy.on_result(r)

    def run_is_active(self) -> bool:
        return self.client.run(self.run_id).get("status") == "running"

    def run(self, poll_s: float = 0.1, results_s: float = 2.0, idle_s: float = 120.0) -> Summary:
        t0 = self.wall()
        last_new = last_results = last_status = t0
        active = True
        while True:
            now = self.wall()
            if self.poll_minute():
                last_new = now
            if now - last_results >= results_s:
                self.poll_results()
                last_results = now
            if now - last_status >= 10.0:
                active = self.run_is_active()
                last_status = now
                log.info(
                    "%s: minute %s, %d asleep, requests %s",
                    self.run_id,
                    self.last_t,
                    len(self.policy.sleeping()),
                    dict(self.summary.requests),
                )
            if not active and now - last_new > idle_s:
                break
            self.sleep(poll_s)
        self.poll_results()
        self.sink.close()
        self.summary.seconds = round(self.wall() - t0, 1)
        return self.summary


def params_from_args(a: argparse.Namespace) -> Params:
    return Params(
        carriers=tuple(a.carriers.split(",")),
        sleep_start_hour=a.sleep_start_hour,
        sleep_end_hour=a.sleep_end_hour,
        wake_hour=a.wake_hour,
        prb_sleep=a.prb_sleep,
        prb_sleep_peak=a.prb_sleep_peak,
        plan_ceiling=a.plan_ceiling,
        prb_wake=a.prb_wake,
        min_absorbers=a.min_absorbers,
        max_share=a.max_share,
        min_sleep_min=a.min_sleep_min,
        min_awake_min=a.min_awake_min,
        max_sinr_drop_db=a.max_sinr_drop_db,
    )


def add_param_args(p: argparse.ArgumentParser) -> None:
    d = Params()
    p.add_argument("--carriers", default=",".join(d.carriers), help="carriers that may sleep")
    p.add_argument("--sleep-start-hour", type=int, default=d.sleep_start_hour)
    p.add_argument("--sleep-end-hour", type=int, default=d.sleep_end_hour)
    p.add_argument("--wake-hour", type=int, default=d.wake_hour)
    p.add_argument("--prb-sleep", type=float, default=d.prb_sleep)
    p.add_argument("--prb-sleep-peak", type=float, default=d.prb_sleep_peak)
    p.add_argument("--plan-ceiling", type=float, default=d.plan_ceiling)
    p.add_argument("--prb-wake", type=float, default=d.prb_wake)
    p.add_argument("--min-absorbers", type=int, default=d.min_absorbers)
    p.add_argument("--max-share", type=float, default=d.max_share)
    p.add_argument("--min-sleep-min", type=int, default=d.min_sleep_min)
    p.add_argument("--min-awake-min", type=int, default=d.min_awake_min)
    p.add_argument("--max-sinr-drop-db", type=float, default=d.max_sinr_drop_db)


def wait_for_run(client: DataApiClient, run_id: str, timeout_s: float = 600.0) -> None:
    """The rApp may start before the run: wait until the data API knows it."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            client.run(run_id)
            return
        except Exception:  # noqa: BLE001 - unknown run (404) until sim.run.v1 is ingested
            if time.monotonic() > deadline:
                raise
            time.sleep(5)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Energy-saving rApp: follow a paced run live")
    p.add_argument("--api", default=os.environ.get("DATA_API_URL", "http://localhost:8080"))
    p.add_argument("--run-id", required=True)
    p.add_argument("--output", choices=["kafka", "jsonl", "none"], default="jsonl")
    p.add_argument("--out", help="jsonl file (default: stdout)")
    p.add_argument("--poll-s", type=float, default=0.1)
    p.add_argument("--idle-s", type=float, default=120.0)
    add_param_args(p)
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    out_file = None
    if a.output == "kafka":
        sink: actions.Sink = actions.kafka_sink_from_env(os.environ.get)
    elif a.output == "jsonl":
        out_file = open(a.out, "w", encoding="utf-8") if a.out else None  # noqa: SIM115
        sink = actions.JsonlSink(out_file)
    else:
        sink = actions.ListSink()
    client = DataApiClient(a.api)
    try:
        wait_for_run(client, a.run_id)
        s = Live(client, a.run_id, sink, params_from_args(a)).run(a.poll_s, idle_s=a.idle_s)
    finally:
        client.close()
        if out_file:
            out_file.close()
    log.info("done: %s", s)
    print(
        f"{s.run_id}: {s.minutes} minutes ({s.skipped} skipped), requests "
        f"{dict(s.requests)}, results {dict(s.results)}, {s.seconds} s",
        file=sys.stderr,
    )
    return 0
