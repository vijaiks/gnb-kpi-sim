"""Fault counts of a run from its seeded schedule, without running it.

    uv run python deploy/scripts/fault-counts.py 45:90 46:14   # SEED:DAYS ...

The schedule depends only on the config and the seed (docs/faults.md), so the counts are known
before a run is generated; they are published that way for blind runs, before any rApp sees them.
A fault counts if it is active at some minute of the run, including a scheduled fault that
started before the run. Prints one JSON line per SEED:DAYS.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter

from sim.config import parse_scenario, read_config
from sim.faults.schedule import FaultSchedule
from sim.pipeline import DayPipeline
from sim.run import with_seed
from sim.topology import build_topology

MINUTES_PER_DAY = 1440


def counts(config: str, seed: int, days: int) -> dict:
    scn = with_seed(parse_scenario(read_config(config)), seed)
    topo = build_topology(scn)
    start = DayPipeline(scn, topo).start_utc
    faults = FaultSchedule(scn, topo, start).faults_between(0, days * MINUTES_PER_DAY)
    first_week = [f for f in faults if f.start_min < 7 * MINUTES_PER_DAY]
    return {
        "seed": seed,
        "days": days,
        "config": config,
        "start_utc": start.isoformat(),
        "total": len(faults),
        "by_type": dict(sorted(Counter(f.type for f in faults).items())),
        "starting_in_first_7_days": dict(sorted(Counter(f.type for f in first_week).items())),
        "by_source": dict(sorted(Counter(f.source for f in faults).items())),
    }


def main(argv: list[str]) -> None:
    if not argv:
        sys.exit("usage: fault-counts.py SEED:DAYS [SEED:DAYS ...]")
    config = os.environ.get("SIM_CONFIG", "config/scenario-1.v2.json")
    for arg in argv:
        seed, days = (int(x) for x in arg.split(":"))
        print(json.dumps(counts(config, seed, days)))


if __name__ == "__main__":
    main(sys.argv[1:])
