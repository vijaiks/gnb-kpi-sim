"""Publish a run's topology again on ran.topology.v1 (current topology schema), for a run
generated from the same config.

Use: runs published before topology schema version 3 have no `timezone`. The topology is a
pure function of the config, so publishing it again with a later published_at supersedes the
old rows in ClickHouse (ReplacingMergeTree on published_at). PM records, labels and run events
are not touched, so the run itself is unchanged.

    python -m sim.tools.republish_topology --run-id p4-90d --config-hash <sim_runs.config_hash>
    make topology-republish RUN_ID=p4-90d        # reads the hash from sim_runs, runs in the sim pod

The config hash of the run (sim_runs.config_hash) must equal the hash of the config here:
a different config could describe different cells, so the tool refuses.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime

from sim.config import config_hash, parse_scenario, read_config
from sim.output.topology import topology_records
from sim.topology import build_topology


def records(raw: dict, run_id: str, expect_hash: str, published_at: str) -> list[dict]:
    got = config_hash(raw)
    if got != expect_hash:
        raise SystemExit(
            f"config hash {got[:12]}... is not the run's {expect_hash[:12]}...: refusing to "
            "publish a topology from a different config"
        )
    scn = parse_scenario(raw)
    return topology_records(scn, build_topology(scn), run_id, got, published_at)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--run-id", required=True)
    p.add_argument("--config-hash", required=True, help="sim_runs.config_hash of the run")
    p.add_argument("--config", default=os.environ.get("SIM_CONFIG", "config/scenario-1.v2.json"))
    a = p.parse_args(argv)

    from sim.run import make_writer, schema_paths

    raw = read_config(a.config)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    recs = records(raw, a.run_id, a.config_hash, now)
    writer = make_writer(
        "kafka", parse_scenario(raw), schema_paths(os.environ.get("SIM_SCHEMAS", "."))
    )
    writer.publish_topology(recs)  # type: ignore[attr-defined]
    print(f"{a.run_id}: published {len(recs)} topology records (published_at {now})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
