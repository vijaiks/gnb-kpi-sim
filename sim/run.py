"""Simulator CLI.

    python -m sim.run --config config/scenario-1.v2.json --mode backfill --days 7 --run-id scn1-dev

ClickHouse connection settings come from the environment (never the command line):
CLICKHOUSE_HOST (localhost), CLICKHOUSE_PORT (8123), CLICKHOUSE_USER (default),
CLICKHOUSE_PASSWORD, CLICKHOUSE_DATABASE (default).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass

from sim.config import ConfigError, config_hash, parse_scenario, read_config
from sim.config.models import Scenario
from sim.counters import RecordBuilder
from sim.engine import Engine, InvariantError
from sim.output import (
    ClickHouseWriter,
    NullWriter,
    RecordValidator,
    RunInfo,
    SchemaValidationError,
    Writer,
    check_run_id,
)
from sim.topology import build_topology, cell_variations
from sim.traffic import TrafficGenerator

log = logging.getLogger("sim")


@dataclass
class Summary:
    run_id: str
    seed: int
    config_hash: str
    schema_version: str
    days: int
    rows: int
    schema_checked: int
    schema_failures: int
    validate: str
    elapsed_s: float


def backfill(
    scn: Scenario,
    run_id: str,
    days: int,
    validator: RecordValidator,
    writer: Writer,
    batch_minutes: int = 60,
    *,
    cfg_hash: str,
) -> Summary:
    """Generate `days` x 1440 ROPs from run.start_time and write them in batches."""
    check_run_id(run_id)
    t0 = time.monotonic()
    topo = build_topology(scn)
    variations = cell_variations(scn, topo)
    traffic = TrafficGenerator(scn, topo, variations)
    engine = Engine(scn, topo, variations)
    builder = RecordBuilder(scn, topo, run_id)

    writer.prepare_run(run_id)
    rows = 0
    rop_index = 0
    batch: list[dict] = []
    for d in range(days):
        t_day = traffic.day(d)
        res = engine.day(t_day)
        for rop in builder.day(t_day, res):
            validator.check_rop(rop, rop_index)
            batch.extend(rop)
            rop_index += 1
            if rop_index % batch_minutes == 0:
                rows += writer.write(batch)
                batch = []
        log.info(
            "day %d/%d done (%s .. +24h UTC), rows so far %d, %.1fs",
            d + 1,
            days,
            t_day.grid.begin_utc[0].isoformat(),
            rows + len(batch),
            time.monotonic() - t0,
        )
    if batch:
        rows += writer.write(batch)
    writer.finish_run(
        RunInfo(
            run_id=run_id,
            seed=scn.run.seed,
            config_hash=cfg_hash,
            schema_version=scn.schema_version,
            scenario_id=scn.scenario_id,
            start_utc=traffic.start_utc,
            days=days,
            rows=rows,
        )
    )
    return Summary(
        run_id=run_id,
        seed=scn.run.seed,
        config_hash=cfg_hash,
        schema_version=scn.schema_version,
        days=days,
        rows=rows,
        schema_checked=validator.stats.checked,
        schema_failures=validator.stats.failures,
        validate=validator.mode,
        elapsed_s=round(time.monotonic() - t0, 1),
    )


def make_writer(kind: str) -> Writer:
    if kind == "none":
        return NullWriter()
    env = os.environ
    return ClickHouseWriter(
        host=env.get("CLICKHOUSE_HOST", "localhost"),
        port=int(env.get("CLICKHOUSE_PORT", "8123")),
        username=env.get("CLICKHOUSE_USER", "default"),
        password=env.get("CLICKHOUSE_PASSWORD", ""),
        database=env.get("CLICKHOUSE_DATABASE", "default"),
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m sim.run", description=__doc__.split("\n")[0])
    p.add_argument("--config", required=True, help="scenario config JSON")
    p.add_argument("--mode", choices=["backfill"], default="backfill")
    p.add_argument("--days", type=int, required=True, help="days to generate (N x 1440 ROPs)")
    p.add_argument("--run-id", required=True, help="run identifier (also the pm_1m partition)")
    p.add_argument("--validate", choices=["all", "sample", "off"], default="sample")
    p.add_argument("--output", choices=["clickhouse", "none"], default="clickhouse")
    p.add_argument("--schema", default="schemas/pm-record.schema.json")
    p.add_argument("--batch-minutes", type=int, default=60, help="ROPs per insert (default 60)")
    args = p.parse_args(argv)
    if args.days < 1:
        p.error("--days must be >= 1")
    if args.batch_minutes < 1:
        p.error("--batch-minutes must be >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args(argv)
    writer: Writer | None = None
    try:
        check_run_id(args.run_id)
        raw = read_config(args.config)
        scn = parse_scenario(raw)
        validator = RecordValidator(args.schema, mode=args.validate)
        writer = make_writer(args.output)
        summary = backfill(
            scn,
            args.run_id,
            args.days,
            validator,
            writer,
            args.batch_minutes,
            cfg_hash=config_hash(raw),
        )
    except (ConfigError, ValueError, RuntimeError) as err:
        if isinstance(err, SchemaValidationError):
            log.error("schema validation failed; the run is incomplete: %s", err)
            return 2
        log.error("%s", err)
        return 1
    except InvariantError as err:
        log.error("engine invariant violated; the run is incomplete: %s", err)
        return 2
    finally:
        if writer is not None:
            writer.close()
    print(json.dumps(asdict(summary)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
