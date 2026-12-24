"""Sleeping-cell rApp: replay a run through the data API and publish alerts on rapp.action.v1.

    python -m rapps.sleeping_cell --api http://localhost:8080 --run-id p4-90d --output jsonl
    python -m rapps.sleeping_cell --api http://data-api.data.svc:8080 --run-id p4-90d \
        --output kafka            # KAFKA_BOOTSTRAP_SERVERS, SCHEMA_REGISTRY_URL from the env

Replay reads the run hour by hour (one /v1/pm query per hour, the next hour fetched while the
current one is processed) and steps the detector minute by minute. Alerts are deterministic:
the same run and parameters give the same alerts and ids (published_at aside).
Reads only the data API; never the fault labels.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from rapps.common import actions
from rapps.common.client import DataApiClient, parse_time
from rapps.sleeping_cell.detector import Cell, Detector, Event, Obs, Params, minutes

RAPP_ID = "sleeping-cell"
RAPP_VERSION = "0.2.1"  # 0.2.1: signal (c), local-time baselines
DU_NAMES = ("CellAvailNRCellDU", "DRB.MeanActiveUeDl", "VS.EsSleepTime")
CU_NAMES = (
    "RRC.ConnEstabAtt",
    "MM.HoExeIntraReq",
    "MM.HoExeIntraSucc",
    "MM.HoExeInterReq",
    "MM.HoExeInterSucc",
)
HOUR = timedelta(hours=1)
log = logging.getLogger("rapps.sleeping_cell")


def cells_from_topology(du_records: list[dict[str, Any]], cu_records: list[dict[str, Any]]):
    """Cells with their DU and CU DNs, neighbours and local time zone. The baselines are per
    local hour of the week, so a cell without a time zone is an error (topology published
    before schema version 3: make topology-republish RUN_ID=...)."""
    cu = {r["cell_id"]: r["dn"] for r in cu_records}
    missing = sorted(r["dn"] for r in du_records if not r.get("timezone"))
    if missing:
        raise RuntimeError(
            f"{len(missing)} cells have no timezone in /v1/topology (e.g. {missing[0]}): "
            "republish the run's topology"
        )
    return [
        Cell(
            r["cell_id"],
            r["gnb_id"],
            r["dn"],
            cu[r["cell_id"]],
            tuple(r["neighbour_cell_ids"]),
            r["timezone"],
        )
        for r in du_records
        if r["cell_id"] in cu
    ]


def observations(records: Iterable[dict[str, Any]]) -> dict[datetime, dict[str, Obs]]:
    """PM records (any order) -> minute -> cell -> Obs."""
    out: dict[datetime, dict[str, Obs]] = {}
    for r in records:
        cls = r["meas_obj_class"]
        if cls not in ("NRCellDU", "NRCellCU"):
            continue
        o = out.setdefault(parse_time(r["begin_time"]), {}).setdefault(r["cell_id"], Obs())
        m = r["measurements"]
        if cls == "NRCellDU":
            o.avail = m.get("CellAvailNRCellDU")
            o.ue = m.get("DRB.MeanActiveUeDl")
            o.es_sleep = float(r.get("vendor_ext", {}).get("VS.EsSleepTime", 0.0))
        else:
            o.rrc = m.get("RRC.ConnEstabAtt")
            req = m.get("MM.HoExeIntraReq", 0.0) + m.get("MM.HoExeInterReq", 0.0)
            succ = m.get("MM.HoExeIntraSucc", 0.0) + m.get("MM.HoExeInterSucc", 0.0)
            o.ho_fail = req - succ
    return out


def to_record(run_id: str, ev: Event, published_at: str) -> dict[str, Any]:
    return actions.alert(
        rapp_id=RAPP_ID,
        rapp_version=RAPP_VERSION,
        run_id=run_id,
        action_type=ev.action_type,
        target_dn=ev.cell.du_dn,
        cell_id=ev.cell.cell_id,
        gnb_id=ev.cell.gnb_id,
        episode_start=ev.episode_start,
        data_time=ev.data_time,
        confidence=ev.confidence,
        evidence=ev.evidence,
        recommended_action="cell_restart"
        if ev.action_type == "sleeping_cell.detected" and ev.confidence == "confirmed"
        else None,
        published_at=published_at,
    )


@dataclass
class Summary:
    run_id: str
    hours: int
    minutes: int
    detected: dict[str, int]
    cleared: int
    open_at_end: int
    seconds: float


def replay(
    client: DataApiClient,
    run_id: str,
    sink: actions.Sink,
    params: Params | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    clock: Callable[[], str] = actions.now_ms,
    validator: actions.Validator | None = None,
) -> Summary:
    t_wall = time.monotonic()
    run = client.run(run_id)
    run_start = parse_time(run["start_utc"])
    start = start or run_start
    end = end or run_start + timedelta(days=run["days"])
    cells = cells_from_topology(
        client.topology(run_id, "NRCellDU"), client.topology(run_id, "NRCellCU")
    )
    if not cells:
        raise RuntimeError(f"run {run_id!r} has no cells in /v1/topology")
    det = Detector(cells, params)
    validator = validator or actions.Validator()
    names = list(DU_NAMES + CU_NAMES)

    def fetch(h: datetime) -> list[dict[str, Any]]:
        return list(client.pm(run_id, h, min(h + HOUR, end), measurements=names))

    hours = []
    h = start
    while h < end:
        hours.append(h)
        h += HOUR
    detected = {"suspected": 0, "confirmed": 0}
    cleared = n_minutes = 0
    with ThreadPoolExecutor(max_workers=1) as pool:
        nxt = pool.submit(fetch, hours[0]) if hours else None
        for i, h in enumerate(hours):
            records = nxt.result()  # type: ignore[union-attr]
            nxt = pool.submit(fetch, hours[i + 1]) if i + 1 < len(hours) else None
            obs = observations(records)
            for t in minutes(h, min(h + HOUR, end)):
                n_minutes += 1
                for ev in det.step(t, obs.get(t, {})):
                    rec = to_record(run_id, ev, clock())
                    validator.check(rec)
                    sink.write(rec)
                    if ev.action_type == "sleeping_cell.detected":
                        detected[ev.confidence] += 1
                    else:
                        cleared += 1
            if (i + 1) % 24 == 0:
                log.info("%s: %d/%d hours, detected %s, cleared %d", run_id, i + 1, len(hours),
                         detected, cleared)  # fmt: skip
    sink.close()
    return Summary(
        run_id,
        len(hours),
        n_minutes,
        detected,
        cleared,
        len(det.open_episodes()),
        round(time.monotonic() - t_wall, 1),
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Sleeping-cell rApp: replay a run, publish alerts")
    p.add_argument("--api", default=os.environ.get("DATA_API_URL", "http://localhost:8080"))
    p.add_argument("--run-id", required=True)
    p.add_argument("--from", dest="start", help="ISO time (default: run start)")
    p.add_argument("--to", dest="end", help="ISO time (default: run end)")
    p.add_argument("--output", choices=["kafka", "jsonl", "none"], default="jsonl")
    p.add_argument("--out", help="jsonl file (default: stdout)")
    d = Params()
    p.add_argument("--k", type=int, default=d.k, help="silent minutes that open an episode")
    p.add_argument("--clear-after", type=int, default=d.clear_after)
    p.add_argument("--mad-k", type=float, default=d.mad_k)
    p.add_argument("--mad-floor", type=float, default=d.mad_floor)
    p.add_argument("--history-weeks", type=int, default=d.history_weeks)
    p.add_argument("--alpha", type=float, default=d.alpha, help="signal (c) significance")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # not one line per request
    params = Params(a.k, a.clear_after, a.mad_k, a.mad_floor, a.history_weeks, alpha=a.alpha)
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
        s = replay(
            client,
            a.run_id,
            sink,
            params,
            parse_time(a.start) if a.start else None,
            parse_time(a.end) if a.end else None,
        )
    finally:
        client.close()
        if out_file:
            out_file.close()
    log.info("done: %s", s)
    print(
        f"{s.run_id}: {s.hours} h, detected {s.detected['confirmed']} confirmed + "
        f"{s.detected['suspected']} suspected, cleared {s.cleared}, open at end "
        f"{s.open_at_end}, {s.seconds} s",
        file=sys.stderr,
    )
    return 0
