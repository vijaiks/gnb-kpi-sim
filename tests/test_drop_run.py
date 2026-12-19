"""deploy/scripts/drop-run.sh refuses to drop a run while its data may still arrive.

A fake kubectl on PATH serves the run status (sim_runs) and the lag of each ClickHouse consumer
group from files, and records whether the drop statements were sent.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from .conftest import REPO_ROOT

SCRIPT = REPO_ROOT / "deploy/scripts/drop-run.sh"
GROUPS = (
    "clickhouse-pm",
    "clickhouse-sim-run",
    "clickhouse-ran-event",
    "clickhouse-topology",
    "clickhouse-rapp-action",
)

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# lag_<group>: one lag value per line, the first is used and dropped on each read (last stays).
# assigned: what system.kafka_consumers reports (table, partitions held); one partition per topic.
args="$*"
if [[ "$args" == *kafka-consumer-groups.sh* ]]; then
  echo "GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID HOST CLIENT-ID"
  rest="$args"
  while [[ "$rest" == *"--group "* ]]; do
    rest="${rest#*--group }"; g="${rest%% *}"
    case "$g" in
      clickhouse-pm) t=ran.pm.v1 ;; clickhouse-sim-run) t=sim.run.v1 ;;
      clickhouse-topology) t=ran.topology.v1 ;; clickhouse-rapp-action) t=rapp.action.v1 ;;
      *) t=ran.event.v1 ;;
    esac
    f="$FAKE_DIR/lag_$g"
    v="$(head -n 1 "$f")"
    if [ "$(wc -l < "$f")" -gt 1 ]; then tail -n +2 "$f" > "$f.tmp" && mv "$f.tmp" "$f"; fi
    if [ "$v" = empty ]; then echo "$g $t 0 - 0 - - - -"  # never written to: no offsets
    elif [ "$v" = uncommitted ]; then echo "$g $t 0 - 10 - - - -"
    else echo "$g $t 0 10 10 $v - - -"; fi
  done
elif [[ "$args" == *clickhouse-0* ]]; then
  sql="$(cat)"
  if [[ "$sql" == *"DROP PARTITION"* ]]; then echo "$sql" >> "$FAKE_DIR/dropped"
  elif [[ "$sql" == *"system.kafka_consumers"* ]]; then cat "$FAKE_DIR/assigned"
  else cat "$FAKE_DIR/status"; fi
else
  exit 2
fi
"""
ASSIGNED_ALL = (
    "pm_kafka\t1\nsim_run_kafka\t1\nran_event_kafka\t1\ntopology_kafka\t1\nrapp_action_kafka\t1\n"
)


@pytest.fixture
def fake(tmp_path: Path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    k = bin_dir / "kubectl"
    k.write_text(FAKE_KUBECTL)
    k.chmod(k.stat().st_mode | stat.S_IEXEC)

    def run(
        status: str, lags: dict[str, list[int]], timeout: int = 0, assigned: str = ASSIGNED_ALL
    ):
        (tmp_path / "status").write_text(status + "\n")
        (tmp_path / "assigned").write_text(assigned)
        for g in GROUPS:
            (tmp_path / f"lag_{g}").write_text("".join(f"{v}\n" for v in lags.get(g, [0])))
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            FAKE_DIR=str(tmp_path),
            DROP_RUN_POLL="0",
        )
        p = subprocess.run(
            ["bash", str(SCRIPT), "ctx", "data", "r1", str(timeout)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = tmp_path / "dropped"
        return p, out.read_text() if out.exists() else ""  # the drop SQL sent, "" if none

    return run


def test_refused_while_a_consumer_group_lags(fake) -> None:
    p, dropped = fake("completed", {"clickhouse-ran-event": [3]})
    assert p.returncode == 1 and not dropped
    assert "refused: not dropping run r1" in p.stderr
    assert "consumer group clickhouse-ran-event lag 3 (needs 0)" in p.stderr


def test_names_a_stuck_consumer_group_and_the_repair(fake) -> None:
    """Lag > 0 while the ClickHouse Kafka table holds no partition (lost after a broker restart):
    waiting cannot help, so the message names the group, the table and make kafka-reattach."""
    p, dropped = fake(
        "running",
        {"clickhouse-sim-run": [1]},
        assigned=ASSIGNED_ALL.replace("sim_run_kafka\t1\n", ""),
    )
    assert p.returncode == 1 and not dropped
    assert (
        "consumer group clickhouse-sim-run is stuck: lag 1, ClickHouse table sim_run_kafka "
        "holds 0 of 1 partitions (repair: make kafka-reattach)"
    ) in p.stderr


def test_refused_while_the_run_is_not_finished(fake) -> None:
    for status in ("running", "missing"):
        p, dropped = fake(status, {})
        assert p.returncode == 1 and not dropped
        assert f"run status is '{status}'" in p.stderr


def test_refused_when_the_lag_cannot_be_read(fake) -> None:
    p, dropped = fake("stopped", {"clickhouse-pm": ["x"]})
    assert p.returncode == 1 and not dropped
    assert "clickhouse-pm lag unknown" in p.stderr


def test_waits_for_the_lag_to_drain_then_drops(fake) -> None:
    p, dropped = fake("completed", {"clickhouse-pm": [120, 40, 0]}, timeout=30)
    assert p.returncode == 0 and dropped, p.stderr
    assert p.stdout.count("waiting: consumer group clickhouse-pm lag") == 2
    assert "dropped run r1" in p.stdout


@pytest.mark.parametrize("status", ["completed", "stopped", "failed"])
def test_drops_a_finished_run_with_no_lag(fake, status) -> None:
    p, dropped = fake(status, {})
    assert p.returncode == 0 and dropped, p.stderr
    for table in ("sim_runs", "ran_events", "topology", "rapp_actions"):
        assert f"DELETE FROM default.{table} WHERE run_id = {{run:String}};" in dropped


def test_an_empty_topic_with_no_committed_offsets_counts_as_no_lag(fake) -> None:
    """rapp.action.v1 before any rApp has published: offsets '-' and log end 0, nothing to read."""
    p, dropped = fake("completed", {"clickhouse-rapp-action": ["empty"]})
    assert p.returncode == 0 and dropped, p.stderr


def test_records_without_a_committed_offset_are_an_unknown_lag(fake) -> None:
    p, dropped = fake("completed", {"clickhouse-rapp-action": ["uncommitted"]})
    assert p.returncode == 1 and not dropped
    assert "clickhouse-rapp-action lag unknown" in p.stderr
