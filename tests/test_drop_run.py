"""deploy/scripts/drop-run.sh refuses to drop a run while its data may still arrive.

A fake kubectl on PATH serves the run status (sim_runs), the lag of each ClickHouse consumer
group and the simulator's control status from files, and records whether the drop statements
were sent. A DETACH/ATTACH (kafka-reattach.sh, called by wait-ingested.sh) gives the table its
partition back and is recorded with its ingest_repairs row.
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
elif [[ "$args" == *"deploy/sim"* ]]; then
  [ -f "$FAKE_DIR/sim_status" ] || exit 1
  cat "$FAKE_DIR/sim_status"
elif [[ "$args" == *clickhouse-0* ]]; then
  sql="$(cat)"
  if [[ "$sql" == *"DROP PARTITION"* ]]; then echo "$sql" >> "$FAKE_DIR/dropped"
  elif [[ "$sql" == *"DETACH TABLE"* ]]; then
    t="${sql#*DETACH TABLE IF EXISTS default.}"; t="${t%%;*}"
    { echo "$args"; echo "$sql"; } >> "$FAKE_DIR/reattached"
    printf '%s\t1\n' "$t" >> "$FAKE_DIR/assigned"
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
        status: str,
        lags: dict[str, list[int]],
        timeout: int = 0,
        assigned: str = ASSIGNED_ALL,
        sim: str | None = '{"state": "idle", "run_id": ""}',
        **extra_env: str,
    ):
        (tmp_path / "status").write_text(status + "\n")
        if sim is not None:
            (tmp_path / "sim_status").write_text(sim + "\n")
        (tmp_path / "assigned").write_text(assigned)
        for g in GROUPS:
            (tmp_path / f"lag_{g}").write_text("".join(f"{v}\n" for v in lags.get(g, [0])))
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            FAKE_DIR=str(tmp_path),
            DROP_RUN_POLL="0",
            REATTACH_POLL="0",
            **extra_env,
        )
        p = subprocess.run(
            ["bash", str(SCRIPT), "ctx", "data", "r1", str(timeout)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = tmp_path / "dropped"
        run.reattached = (
            (tmp_path / "reattached").read_text() if (tmp_path / "reattached").exists() else ""
        )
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


@pytest.mark.parametrize("status", ["completed", "stopped", "failed", "interrupted"])
def test_drops_a_finished_run_with_no_lag(fake, status) -> None:
    p, dropped = fake(status, {})
    assert p.returncode == 0 and dropped, p.stderr
    for table in ("sim_runs", "ran_events", "topology", "rapp_actions", "ingest_repairs"):
        assert f"DELETE FROM default.{table} WHERE run_id = {{run:String}};" in dropped


def test_an_empty_topic_with_no_committed_offsets_counts_as_no_lag(fake) -> None:
    """rapp.action.v1 before any rApp has published: offsets '-' and log end 0, nothing to read."""
    p, dropped = fake("completed", {"clickhouse-rapp-action": ["empty"]})
    assert p.returncode == 0 and dropped, p.stderr


def test_records_without_a_committed_offset_are_an_unknown_lag(fake) -> None:
    p, dropped = fake("completed", {"clickhouse-rapp-action": ["uncommitted"]})
    assert p.returncode == 1 and not dropped
    assert "clickhouse-rapp-action lag unknown" in p.stderr


# --- FORCE=1 -------------------------------------------------------------------------------


def test_force_drops_a_run_left_running_once_the_lag_is_zero(fake) -> None:
    p, dropped = fake("running", {}, FORCE="1")
    assert p.returncode == 0 and dropped, p.stderr
    assert "FORCE=1: not checking the status of r1 in sim_runs (simulator: idle" in p.stdout


def test_force_still_requires_lag_zero(fake) -> None:
    p, dropped = fake("running", {"clickhouse-pm": [5]}, FORCE="1")
    assert p.returncode == 1 and not dropped
    assert "consumer group clickhouse-pm lag 5 (needs 0)" in p.stderr
    assert "run status" not in p.stderr


@pytest.mark.parametrize("state", ["running", "stopping"])
def test_force_refuses_while_the_simulator_runs_that_run(fake, state) -> None:
    p, dropped = fake("running", {}, sim=f'{{"state": "{state}", "run_id": "r1"}}', FORCE="1")
    assert p.returncode == 1 and not dropped
    assert f"refused: the simulator is running r1 ({state})" in p.stderr


def test_force_drops_while_the_simulator_runs_another_run(fake) -> None:
    p, dropped = fake("running", {}, sim='{"state": "running", "run_id": "r2"}', FORCE="1")
    assert p.returncode == 0 and dropped, p.stderr


def test_force_refuses_when_the_simulator_status_cannot_be_read(fake) -> None:
    p, dropped = fake("running", {}, sim=None, FORCE="1")
    assert p.returncode == 1 and not dropped
    assert "FORCE=1 needs the simulator status" in p.stderr


# --- automatic re-attach in wait-ingested.sh ---------------------------------------------------

NO_SIM_RUN = ASSIGNED_ALL.replace("sim_run_kafka\t1\n", "")


def test_a_stuck_consumer_is_reattached_logged_and_recorded(fake) -> None:
    p, dropped = fake(
        "completed",
        {"clickhouse-sim-run": [1, 1, 1, 0]},
        timeout=30,
        assigned=NO_SIM_RUN,
        REATTACH_AFTER="0",
    )
    assert p.returncode == 0 and dropped, p.stderr
    assert (
        "auto-reattach: consumer group clickhouse-sim-run is stuck for 0s (lag 1, sim_run_kafka "
        "holds 0 of 1 partitions): re-attaching sim_run_kafka"
    ) in p.stdout
    log = fake.reattached
    assert log.count("DETACH TABLE IF EXISTS default.sim_run_kafka;") == 1
    assert "INSERT INTO default.ingest_repairs" in log
    for arg in (
        "--param_run=r1",
        "--param_source=wait-ingested",
        "--param_tbl=sim_run_kafka",
        "--param_reason=stuck",
        "--param_held=0",
        "--param_total=1",
    ):
        assert arg in log


def test_reattach_waits_for_the_grace_period(fake) -> None:
    """A consumer seen stuck once (a rebalance in progress) is not re-attached before
    REATTACH_AFTER seconds."""
    p, dropped = fake("completed", {"clickhouse-sim-run": [1]}, assigned=NO_SIM_RUN)
    assert p.returncode == 1 and not dropped
    assert not fake.reattached and "auto-reattach" not in p.stdout


def test_reattach_off(fake) -> None:
    p, dropped = fake(
        "completed",
        {"clickhouse-sim-run": [1]},
        timeout=1,
        assigned=NO_SIM_RUN,
        REATTACH="0",
        REATTACH_AFTER="0",
    )
    assert p.returncode == 1 and not dropped
    assert not fake.reattached
    assert "sim_run_kafka holds 0 of 1 partitions (repair: make kafka-reattach)" in p.stderr


def test_two_stuck_consumers_are_reattached_together(fake) -> None:
    """Both repaired in one kafka-reattach call: the first is not reported as failed while the
    second is still waiting for its turn."""
    p, dropped = fake(
        "completed",
        {"clickhouse-sim-run": [1, 1, 1, 0], "clickhouse-ran-event": [2, 2, 2, 0]},
        timeout=30,
        assigned=NO_SIM_RUN.replace("ran_event_kafka\t1\n", ""),
        REATTACH_AFTER="0",
    )
    assert p.returncode == 0 and dropped, p.stderr
    log = fake.reattached
    for t in ("sim_run_kafka", "ran_event_kafka"):
        assert log.count(f"DETACH TABLE IF EXISTS default.{t};") == 1
        assert f"re-attaching {t}" in p.stdout
    assert "did not restore" not in p.stderr
