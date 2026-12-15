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
GROUPS = ("clickhouse-pm", "clickhouse-sim-run", "clickhouse-ran-event")

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# lag_<group>: one lag value per line, the first is used and dropped on each read (last stays)
args="$*"
if [[ "$args" == *kafka-consumer-groups.sh* ]]; then
  g="${args##*--group }"; g="${g%% *}"
  f="$FAKE_DIR/lag_$g"
  v="$(head -n 1 "$f")"
  if [ "$(wc -l < "$f")" -gt 1 ]; then tail -n +2 "$f" > "$f.tmp" && mv "$f.tmp" "$f"; fi
  echo "GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID HOST CLIENT-ID"
  echo "$g t 0 10 10 $v - - -"
elif [[ "$args" == *clickhouse-0* ]]; then
  sql="$(cat)"
  if [[ "$sql" == *"DROP PARTITION"* ]]; then echo "$sql" >> "$FAKE_DIR/dropped"
  else cat "$FAKE_DIR/status"; fi
else
  exit 2
fi
"""


@pytest.fixture
def fake(tmp_path: Path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    k = bin_dir / "kubectl"
    k.write_text(FAKE_KUBECTL)
    k.chmod(k.stat().st_mode | stat.S_IEXEC)

    def run(status: str, lags: dict[str, list[int]], timeout: int = 0):
        (tmp_path / "status").write_text(status + "\n")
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
        return p, (tmp_path / "dropped").exists()

    return run


def test_refused_while_a_consumer_group_lags(fake) -> None:
    p, dropped = fake("completed", {"clickhouse-ran-event": [3]})
    assert p.returncode == 1 and not dropped
    assert "refused: not dropping run r1" in p.stderr
    assert "consumer group clickhouse-ran-event lag 3 (needs 0)" in p.stderr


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
