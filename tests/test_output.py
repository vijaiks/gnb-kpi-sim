import copy
from datetime import UTC, datetime

import pytest

from sim.config import load_scenario
from sim.counters import RecordBuilder
from sim.engine import Engine
from sim.output import (
    COLUMNS,
    RUN_COLUMNS,
    ClickHouseWriter,
    RecordValidator,
    RunInfo,
    SchemaValidationError,
    check_run_id,
    record_to_row,
)
from sim.timeutil import UTC as SIM_UTC
from sim.topology import build_topology
from sim.traffic import TrafficGenerator

from .conftest import REPO_ROOT

SCHEMA = REPO_ROOT / "schemas/pm-record.schema.json"


@pytest.fixture(scope="module")
def day_rops():
    """All ROPs of one simulated day (1440 x 306 records: 150 cells x 2 + 3 gNBs x 2)."""
    scn = load_scenario(REPO_ROOT / "config/scenario-1.v2.json")
    topo = build_topology(scn)
    t = TrafficGenerator(scn, topo).day(0)
    res, gnbs = Engine(scn, topo).day_with_gnbs(t)
    return list(RecordBuilder(scn, topo, "test-run").day(t, res, gnbs))


@pytest.mark.slow  # full schema check of a whole day
def test_every_record_of_a_day_validates(day_rops) -> None:
    v = RecordValidator(SCHEMA, mode="all")
    for i, rop in enumerate(day_rops):
        v.check_rop(rop, i)
    assert v.stats.checked == 1440 * 306
    assert v.stats.failures == 0


def test_sample_mode_checks_first_rop_then_every_nth(day_rops) -> None:
    v = RecordValidator(SCHEMA, mode="sample", sample_every=1000)
    for i, rop in enumerate(day_rops[:10]):
        v.check_rop(rop, i)
    # ROP 0: all 306 records; ROPs 1-9 (records 306..3059): every 1000th -> 1000, 2000, 3000
    assert v.stats.checked == 306 + 3


def test_off_mode_checks_nothing(day_rops) -> None:
    v = RecordValidator(SCHEMA, mode="off")
    v.check_rop(day_rops[0], 0)
    assert v.stats.checked == 0


def test_invalid_record_is_rejected(day_rops) -> None:
    rop = copy.deepcopy(day_rops[0])
    rop[0]["measurements"]["CARR.WBCQIDist"][3] = -1
    v = RecordValidator(SCHEMA, mode="sample")
    with pytest.raises(SchemaValidationError, match="CARR.WBCQIDist"):
        v.check_rop(rop, 0)
    assert v.stats.failures == 1


def test_record_to_row(day_rops) -> None:
    du = record_to_row(day_rops[0][0])
    cu = record_to_row(day_rops[0][1])
    row = dict(zip(COLUMNS, du, strict=True))
    assert row["begin_time"] == datetime(2026, 1, 5, 8, tzinfo=UTC)
    assert row["meas_obj_class"] == "NRCellDU" and row["cell_id"] == "gnb1001-c001"
    dists = {"CARR.WBCQIDist": 16, "RRU.PrbTotDlDist": 10, "CARR.PDSCHMCSDist": 28}
    dists["CARR.PUSCHMCSDist"] = 28
    assert {k: len(v) for k, v in row["dists"].items()} == dists
    assert not set(dists) & set(row["counters"])
    assert all(isinstance(v, float) for v in row["counters"].values())
    assert row["suspect"] == 0 and row["active_faults"] == []
    assert dict(zip(COLUMNS, cu, strict=True))["vendor_ext"] == {}


@pytest.mark.parametrize("bad", ["", "x'; DROP TABLE pm_1m; --", "a b", "-lead", "x" * 65])
def test_run_id_rejects_unsafe_values(bad) -> None:
    with pytest.raises(ValueError):
        check_run_id(bad)


class FakeClient:
    def __init__(self, exists: str = "1") -> None:
        self.commands: list[str] = []
        self.inserts: list[tuple] = []
        self._exists = exists

    def command(self, sql: str):
        self.commands.append(sql)
        return self._exists if sql.startswith("EXISTS") else None

    def insert(self, table, rows, column_names):
        self.inserts.append((table, rows, column_names))

    def close(self) -> None:
        pass


def test_writer_drops_partition_then_inserts(day_rops) -> None:
    fake = FakeClient()
    w = ClickHouseWriter("h", 8123, "u", "p", client=fake)
    start = datetime(2026, 1, 5, 8, tzinfo=SIM_UTC)  # tzdata zone: cannot be deep-copied
    info = RunInfo(
        "scn1-dev", "running", 42, "ab" * 32, "2.3", "scenario-1", "backfill", "max", start, 7
    ).at()
    w.start_run(info, [])
    assert fake.commands[-2:] == [
        "DELETE FROM sim_runs WHERE run_id = 'scn1-dev'",
        "ALTER TABLE pm_1m DROP PARTITION 'scn1-dev'",
    ]
    assert fake.inserts[0][0] == "sim_runs" and fake.inserts[0][1][0][1] == "running"
    assert w.write(day_rops[0]) == 306
    table, rows, cols = fake.inserts[1]
    assert table == "pm_1m" and cols == list(COLUMNS) and len(rows) == 306
    done = info.at(status="completed", rops=1, rows=306)
    w.finish_run(done)
    table, rows, cols = fake.inserts[2]
    assert table == "sim_runs" and cols == list(RUN_COLUMNS)
    assert rows == [done.row()]
    assert rows[0][:3] == ("scn1-dev", "completed", 42) and rows[0][8] == start


def test_writer_requires_table() -> None:
    with pytest.raises(RuntimeError, match="make migrate"):
        ClickHouseWriter("h", 8123, "u", "p", client=FakeClient(exists="0"))
