import json

import pytest

from sim.config import config_hash
from sim.run import main, parse_args

from .conftest import REPO_ROOT

CONFIG = str(REPO_ROOT / "config/scenario-1.v2.json")
SCHEMA = str(REPO_ROOT / "schemas/pm-record.schema.json")


def test_one_day_backfill_without_output(capsys) -> None:
    rc = main(
        [
            "--config",
            CONFIG,
            "--schema",
            SCHEMA,
            "--days",
            "1",
            "--run-id",
            "t1",
            "--output",
            "none",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["rows"] == 150 * 2 * 1440
    assert summary["schema_failures"] == 0
    # first ROP: all 300 records; afterwards every 1000th record index
    expected = 300 + sum(1 for n in range(300, 150 * 2 * 1440) if n % 1000 == 0)
    assert summary["schema_checked"] == expected == 731
    assert summary["validate"] == "sample"
    assert summary["schema_version"] == "2.1"
    assert summary["config_hash"] == config_hash(json.loads(open(CONFIG).read()))


def test_invalid_run_id_exits_1() -> None:
    rc = main(["--config", CONFIG, "--days", "1", "--run-id", "bad id", "--output", "none"])
    assert rc == 1


def test_bad_config_exits_1(tmp_path) -> None:
    p = tmp_path / "c.json"
    p.write_text("{}")
    assert main(["--config", str(p), "--days", "1", "--run-id", "x", "--output", "none"]) == 1


def test_days_must_be_positive() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--config", CONFIG, "--days", "0", "--run-id", "x"])
