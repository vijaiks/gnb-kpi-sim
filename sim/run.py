"""Simulator run loop and CLI.

    python -m sim.run --config config/scenario-1.v2.json --mode backfill --days 7 --run-id scn1-dev
    python -m sim.run ... --mode accelerated --speed 1440 --days 1 --run-id paced
    python -m sim.run ... --mode realtime --run-id live          # until Ctrl-C

Modes (sim/pacing.py): backfill = no pacing ("speed max"); accelerated = one ROP every
60/speed s (speed may be "max"); realtime = one ROP per minute of wall clock, starting at the
current UTC minute. Output: kafka (default), clickhouse (direct, for tests), parquet (files in
--out DIR, no cluster; sim/output/parquet.py) or none.

Connection settings come from the environment, never the command line:
  KAFKA_BOOTSTRAP_SERVERS (default: output.kafka.bootstrap_servers of the config)
  SCHEMA_REGISTRY_URL  Apicurio Registry (Kafka output; the Helm chart sets it). Unset: records
                       carry no registry headers (one warning); validation is unchanged.
  REDIS_URL (default: output.redis.url), REDIS_PASSWORD      (only with --latest-cache)
  CLICKHOUSE_HOST, CLICKHOUSE_PORT, CLICKHOUSE_USER, CLICKHOUSE_PASSWORD, CLICKHOUSE_DATABASE
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from sim.actions.handler import ActionHandler, Decision
from sim.actions.sources import ActionSource, KafkaSource, ReplaySource
from sim.config import ConfigError, config_hash, parse_scenario, read_config
from sim.config.models import Scenario
from sim.counters import RecordBuilder
from sim.engine import InvariantError
from sim.faults.apply import DayFaults
from sim.labels import LabelTracker
from sim.output import (
    ClickHouseWriter,
    NullWriter,
    RecordValidator,
    RunInfo,
    SchemaValidationError,
    Writer,
    check_run_id,
)
from sim.output.kafka import KINDS as KAFKA_KINDS
from sim.output.kafka import OPTIONAL_KINDS as KAFKA_OPTIONAL
from sim.output.kafka import DeliveryError, KafkaWriter, LocalSchema
from sim.output.parquet import ParquetWriter
from sim.output.redis_latest import LatestCache, redis_client
from sim.output.topology import topology_records
from sim.pacing import Mode, Pacer, parse_speed, speed_label
from sim.pipeline import DayPipeline
from sim.tools.schema_registry import Manifest, Registry, Resolved, resolve, sha256
from sim.topology import build_topology, cell_variations

log = logging.getLogger("sim")

SCHEMAS = {
    "pm": "schemas/pm-record.schema.json",
    "topology": "schemas/topology-record.schema.json",
    "run": "schemas/run-event.schema.json",
    "event": "schemas/event-record.schema.json",
    "action": "schemas/rapp-action.schema.json",
}
REPO = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class RunRequest:
    run_id: str
    mode: Mode = "backfill"
    speed: float | None = None  # None = max (no pacing); ignored for realtime
    days: int | None = None  # None = until stopped (realtime / accelerated only)
    seed: int | None = None  # None = run.seed of the config
    start_utc: datetime | None = None  # None: realtime = now (minute), else run.start_time


@dataclass
class Summary:
    run_id: str
    status: str
    seed: int
    config_hash: str
    schema_version: str
    mode: str
    speed: str
    days: int
    rops: int
    rows: int
    labels: int  # fault and scenario labels published on ran.event.v1
    actions_applied: int  # control requests applied (cell_sleep / cell_wake)
    actions_rejected: int
    schema_checked: int
    schema_failures: int
    validate: str
    elapsed_s: float


def with_seed(scn: Scenario, seed: int | None) -> Scenario:
    if seed is None or seed == scn.run.seed:
        return scn
    return scn.model_copy(update={"run": scn.run.model_copy(update={"seed": seed})})


def floor_minute(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(second=0, microsecond=0)


def run_simulation(
    scn: Scenario,
    req: RunRequest,
    *,
    cfg_hash: str,
    validator: RecordValidator,
    writer: Writer,
    cache: LatestCache | None = None,
    stop: threading.Event | None = None,
    pacer: Pacer | None = None,
    on_progress: Callable[[RunInfo], None] | None = None,
    batch_minutes: int = 60,
    event_validator: RecordValidator | None = None,
    actions: ActionSource | None = None,
    on_results: Callable[[list[dict]], None] | None = None,
) -> Summary:
    """Generate ROPs from the start time, pace them, validate, and hand them to the writer.

    Labels (sim/labels.py) are published before the ROP of the minute they belong to; when the
    run ends, faults and events still running get a truncated end label at the stop time. Every
    label is validated against the event schema (event_validator, default: all labels against
    schemas/event-record.schema.json).

    actions: control requests (sim/actions). Requests that arrive while ROP k is pending are
    decided at ROP k (the first ROP not yet published); when one is applied, the day is computed
    again with the new sleep state and the run continues at ROP k with the new records. Each
    decision's control_result goes to on_results (validated against the action schema) before
    ROP k is written. A replayed log must apply every request again, or the run fails."""
    check_run_id(req.run_id)
    if req.days is None and req.mode == "backfill":
        raise ValueError("backfill needs a number of days")
    if req.days is not None and req.days < 1:
        raise ValueError("days must be >= 1")
    t0 = time.monotonic()
    scn = with_seed(scn, req.seed)
    gran = scn.pm.granularity_sec
    pacer = pacer or Pacer(req.mode, req.speed, gran)
    if req.start_utc is not None:
        start = req.start_utc
    elif req.mode == "realtime":
        start = floor_minute(datetime.now(UTC))
    else:
        start = None
    topo = build_topology(scn)
    variations = cell_variations(scn, topo)
    pipeline = DayPipeline(scn, topo, variations, start_utc=start)
    builder = RecordBuilder(scn, topo, req.run_id)
    labels = LabelTracker(req.run_id, topo, pipeline.start_utc)
    events = event_validator or RecordValidator(REPO / SCHEMAS["event"], mode="all")
    handler = (
        ActionHandler(scn.actions, topo, pipeline.start_utc, gran)
        if actions is not None and scn.actions.enabled
        else None
    )
    result_check = RecordValidator(REPO / SCHEMAS["action"], mode="all") if handler else None
    applied = rejected = 0

    def publish(batch_labels: list[dict]) -> None:
        if batch_labels:
            events.check_rop(batch_labels, 0)
            writer.write_events(batch_labels)

    info = RunInfo(
        run_id=req.run_id,
        status="running",
        seed=scn.run.seed,
        config_hash=cfg_hash,
        schema_version=scn.schema_version,
        scenario_id=scn.scenario_id,
        mode=req.mode,
        speed=speed_label(pacer.speed),
        start_utc=pipeline.start_utc,
        days=req.days or 0,
    ).at()
    topo_recs = topology_records(scn, topo, req.run_id, cfg_hash, info.event()["event_time"])
    writer.start_run(info, topo_recs)

    rop_index = 0
    batch: list[dict] = []
    status = "completed"
    try:
        day = 0
        while req.days is None or day < req.days:
            es = handler.state.day_mask(day) if handler is not None else None
            sim_day = pipeline.day(day, es)
            labels.add_day(sim_day)
            t_day = sim_day.traffic
            rops = builder.day(t_day, sim_day.results, sim_day.gnbs, sim_day.faults)
            for i in range(len(t_day.grid.begin_utc)):
                if stop is not None and stop.is_set():
                    status = "stopped"
                    break
                if pacer.paced and not pacer.wait(rop_index, t_day.grid.begin_utc[i], stop):
                    status = "stopped"
                    break
                if handler is not None and actions is not None:
                    reqs = actions.poll(rop_index, t_day.grid.begin_utc[i])
                    if reqs:
                        decided = _decide(
                            handler, reqs, rop_index, sim_day.faults, i, actions.replay
                        )
                        results = [handler.result(d) for d in decided]
                        assert result_check is not None
                        result_check.check_rop(results, 0)
                        if on_results is not None and results:
                            on_results(results)
                        n_applied = sum(d.applied for d in decided)
                        applied += n_applied
                        rejected += len(decided) - n_applied
                        if n_applied:
                            sim_day = pipeline.day(day, handler.state.day_mask(day))
                            rops = builder.day(
                                t_day, sim_day.results, sim_day.gnbs, sim_day.faults, start=i
                            )
                            pacer.reanchor(rop_index + 1)
                rop = next(rops)
                if (label := speed_label(pacer.speed)) != info.speed:  # set via the control API
                    info = info.at(speed=label, rops=rop_index, rows=writer.delivered)
                    writer.update_run(info, "speed_changed")
                publish(labels.at(rop_index))
                validator.check_rop(rop, rop_index)
                rop_index += 1
                if pacer.paced:  # deliver each ROP as soon as it is due
                    writer.write(rop)
                    writer.flush()
                    if cache is not None:
                        cache.put(rop)
                else:
                    batch.extend(rop)
                    if rop_index % batch_minutes == 0:
                        writer.write(batch)
                        batch = []
                if on_progress is not None and (pacer.paced or rop_index % batch_minutes == 0):
                    on_progress(info.at(rops=rop_index, rows=writer.delivered))
            if status == "stopped":
                break
            log.info(
                "day %d done (%s .. +24h UTC), rops %d, %.1fs",
                day + 1,
                t_day.grid.begin_utc[0].isoformat(),
                rop_index,
                time.monotonic() - t0,
            )
            day += 1
        publish(labels.finish(rop_index))
        if batch:
            writer.write(batch)
        writer.flush()
    except BaseException:
        try:
            publish(labels.finish(rop_index))  # close what is open, at the failure time
        except Exception:  # noqa: BLE001 - report the original error, not the follow-up
            log.exception("could not publish the end labels of the failed run")
        try:
            writer.finish_run(info.at(status="failed", rops=rop_index, rows=writer.delivered))
        except Exception:  # noqa: BLE001 - report the original error, not the follow-up
            log.exception("could not record the failed run")
        raise
    final = info.at(status=status, rops=rop_index, rows=writer.delivered)
    writer.finish_run(final)
    if on_progress is not None:
        on_progress(final)
    return Summary(
        run_id=req.run_id,
        status=status,
        seed=scn.run.seed,
        config_hash=cfg_hash,
        schema_version=scn.schema_version,
        mode=req.mode,
        speed=final.speed,
        days=final.days,
        rops=rop_index,
        rows=final.rows,
        labels=labels.published,
        actions_applied=applied,
        actions_rejected=rejected,
        schema_checked=validator.stats.checked,
        schema_failures=validator.stats.failures,
        validate=validator.mode,
        elapsed_s=round(time.monotonic() - t0, 1),
    )


def _decide(
    handler: ActionHandler,
    reqs: list[dict],
    minute: int,
    faults: DayFaults,
    day_minute: int,
    replay: bool,
) -> list[Decision]:
    """Decide the requests seen at ROP `minute` (minute `day_minute` of the day)."""
    types = {f.fault_id: f.type for f in faults.faults}

    def faults_at(pos: int) -> set[str]:
        return {types[s.fault_id] for s in faults.cell_spans[pos] if s.lo <= day_minute < s.hi}

    out = []
    for r in reqs:
        d = handler.decide(r, minute, faults_at)
        if d is None:
            continue
        if replay and not d.applied:
            raise RuntimeError(
                f"replayed action {r['action_id']} rejected ({d.reject_reason}) at ROP {minute}: "
                "the log does not belong to this config and seed"
            )
        out.append(d)
    return out


# --- wiring ---------------------------------------------------------------------------------


def schema_paths(base: str | Path = ".") -> dict[str, Path]:
    return {k: Path(base) / v for k, v in SCHEMAS.items()}


def make_writer(
    kind: str,
    scn: Scenario,
    schemas: dict[str, Path],
    out: str | None = None,
    origin: str | None = None,
) -> Writer:
    """origin: Kafka only, the sim.origin header of run events (the service sets "service")."""
    env = os.environ
    if kind == "none":
        return NullWriter()
    if kind == "parquet":
        if not out:
            raise ValueError("--output parquet needs --out DIR")
        return ParquetWriter(out)
    if kind == "kafka":
        root = schemas["pm"].parent  # schemas/ with registry.json
        url = env.get("SCHEMA_REGISTRY_URL", "").strip()
        resolved: dict[str, Resolved | LocalSchema]
        if url:
            resolved = dict(resolve(Registry(url), Manifest.load(root / "registry.json"), root))
        else:
            log.warning(
                "SCHEMA_REGISTRY_URL is not set: Kafka records carry no registry headers "
                "(schema.sha256 only); records are still validated against the local schemas"
            )
            resolved = {
                k: LocalSchema(sha256(schemas[k].read_text(encoding="utf-8")))
                for k in (*KAFKA_KINDS, *KAFKA_OPTIONAL)
            }
        return KafkaWriter(
            env.get("KAFKA_BOOTSTRAP_SERVERS", scn.output.kafka.bootstrap_servers),
            scn.output.kafka.topics,
            resolved,
            origin=origin,
        )
    return ClickHouseWriter(
        host=env.get("CLICKHOUSE_HOST", "localhost"),
        port=int(env.get("CLICKHOUSE_PORT", "8123")),
        username=env.get("CLICKHOUSE_USER", "default"),
        password=env.get("CLICKHOUSE_PASSWORD", ""),
        database=env.get("CLICKHOUSE_DATABASE", "default"),
    )


def live_source(scn: Scenario, run_id: str) -> KafkaSource:
    """Control requests of run_id from rapp.action.v1, schema-checked as they arrive."""
    topic = scn.output.kafka.topics.get("action")
    if not topic:
        raise ValueError("output.kafka.topics has no 'action' topic")
    check = RecordValidator(REPO / SCHEMAS["action"], mode="all")
    return KafkaSource(
        os.environ.get("KAFKA_BOOTSTRAP_SERVERS", scn.output.kafka.bootstrap_servers),
        topic,
        run_id,
        validate=lambda rec: check.check_rop([rec], 0),
    )


def result_sinks(writer: Writer, log_path: str | None) -> Callable[[list[dict]], None]:
    """control_result records to Kafka (when the writer publishes them) and to a JSON-lines
    action log (when log_path is set)."""
    publish = getattr(writer, "write_actions", None)

    def sink(records: list[dict]) -> None:
        if publish is not None:
            publish(records)
        if log_path:
            with open(log_path, "a", encoding="utf-8") as f:
                for r in records:
                    f.write(json.dumps(r, separators=(",", ":")) + "\n")

    return sink


def make_cache(scn: Scenario) -> LatestCache:
    r = scn.output.redis
    client = redis_client(os.environ.get("REDIS_URL", r.url), os.environ.get("REDIS_PASSWORD"))
    return LatestCache(client, r.latest_kpi_key, r.latest_ttl_rops * scn.pm.granularity_sec)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m sim.run", description=__doc__.split("\n")[0])
    p.add_argument("--config", required=True, help="scenario config JSON")
    p.add_argument("--mode", choices=["backfill", "accelerated", "realtime"], default="backfill")
    p.add_argument("--speed", default="max", help="accelerated: speed factor or 'max'")
    p.add_argument("--days", type=int, help="days to generate (N x 1440 ROPs); omit = until Ctrl-C")
    p.add_argument("--run-id", required=True, help="run identifier (also the pm_1m partition)")
    p.add_argument("--seed", type=int, help="override run.seed")
    p.add_argument("--validate", choices=["all", "sample", "off"], default="sample")
    p.add_argument("--output", choices=["kafka", "clickhouse", "parquet", "none"], default="kafka")
    p.add_argument("--out", help="--output parquet: directory for pm/events.parquet, run.json")
    p.add_argument("--latest-cache", action="store_true", help="paced modes: Redis pm:latest:*")
    p.add_argument("--schemas", default=".", help="directory containing schemas/")
    p.add_argument("--batch-minutes", type=int, default=60, help="ROPs per write when unpaced")
    p.add_argument(
        "--actions",
        help="replay an action log (control_result JSON lines of an earlier run): its applied "
        "requests again at their effective ROPs",
    )
    p.add_argument(
        "--live-actions",
        action="store_true",
        help="apply control requests of this run from rapp.action.v1 (Kafka; paced runs)",
    )
    p.add_argument("--action-log", help="write this run's control_result records (JSON lines)")
    args = p.parse_args(argv)
    if args.days is not None and args.days < 1:
        p.error("--days must be >= 1")
    if args.days is None and args.mode == "backfill":
        p.error("--days is required in backfill mode")
    if args.output == "parquet" and not args.out:
        p.error("--output parquet needs --out DIR")
    if args.batch_minutes < 1:
        p.error("--batch-minutes must be >= 1")
    try:
        args.speed = parse_speed(args.speed)
    except ValueError as err:
        p.error(str(err))
    return args


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args(argv)
    writer: Writer | None = None
    source: ActionSource | None = None
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        check_run_id(args.run_id)
        raw = read_config(args.config)
        scn = parse_scenario(raw)
        schemas = schema_paths(args.schemas)
        validator = RecordValidator(schemas["pm"], mode=args.validate)
        event_validator = RecordValidator(schemas["event"], mode="all")
        writer = make_writer(args.output, scn, schemas, args.out)
        cache = make_cache(scn) if args.latest_cache else None
        req = RunRequest(args.run_id, args.mode, args.speed, args.days, args.seed)
        if args.actions and args.live_actions:
            raise ValueError("--actions (replay) and --live-actions exclude each other")
        if args.actions:
            source = ReplaySource.from_file(args.actions, args.run_id)
            log.info("replaying %d applied actions from %s", source.count, args.actions)
        elif args.live_actions:
            source = live_source(scn, args.run_id)
        sinks = result_sinks(writer, args.action_log)
        try:
            summary = run_simulation(
                scn,
                req,
                cfg_hash=config_hash(raw),
                validator=validator,
                writer=writer,
                cache=cache,
                stop=stop,
                batch_minutes=args.batch_minutes,
                event_validator=event_validator,
                actions=source,
                on_results=sinks,
            )
        except KeyboardInterrupt:
            log.warning("interrupted")
            return 130
    except (ConfigError, ValueError, RuntimeError) as err:
        if isinstance(err, SchemaValidationError | DeliveryError):
            log.error("run failed and is incomplete: %s", err)
            return 2
        log.error("%s", err)
        return 1
    except InvariantError as err:
        log.error("engine invariant violated; the run is incomplete: %s", err)
        return 2
    finally:
        if source is not None:
            source.close()
        if writer is not None:
            writer.close()
    print(json.dumps(asdict(summary)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
