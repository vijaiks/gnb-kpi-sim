"""Fault edges in a non-UTC run: the minutes whose counters show a fault's effect are exactly
the minutes its labels cover, at both edges, for a fault crossing UTC midnight and one
crossing local midnight (the run-day boundary).

Two zones, one on each side of UTC: America/Los_Angeles (UTC midnight = 16:00 PST) and
Asia/Tokyo (UTC midnight = 09:00 JST). Both are business hours, so the target cell carries
traffic on both sides of each edge, and an idle minute can only come from the fault.
"""

import copy
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from sim.config import config_hash, parse_scenario
from sim.output import NullWriter, RecordValidator
from sim.run import RunRequest, run_simulation
from sim.topology import build_topology

from .conftest import REPO_ROOT

pytestmark = pytest.mark.slow  # full-day runs in two time zones

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
DAY0 = datetime(2026, 1, 5)  # local run start 00:00, Monday; no DST change in either zone
MARGIN = 30  # minutes checked on each side of a fault


class CellRecords(NullWriter):
    """Keeps the labels, and the DU and CU records of the given cells by (cell, minute)."""

    def __init__(self, cells: set[str], run_start: datetime) -> None:
        super().__init__()
        self.cells, self.t0 = cells, run_start
        self.labels_seen: list[dict] = []
        self.du: dict[tuple[str, int], dict] = {}
        self.cu: dict[tuple[str, int], dict] = {}

    def write(self, records):
        for r in records:
            if r.get("cell_id") in self.cells:
                m = minute(self.t0, r["begin_time"])
                by_class = self.du if r["meas_obj_class"] == "NRCellDU" else self.cu
                by_class[(r["cell_id"], m)] = r
        return super().write(records)

    def write_events(self, labels):
        self.labels_seen.extend(labels)
        return super().write_events(labels)


def minute(t0: datetime, iso: str) -> int:
    return int((datetime.fromisoformat(iso) - t0).total_seconds() // 60)


def first_cell(scn, persona: str) -> str:
    return next(c.cell_id for c in build_topology(scn).cells if c.persona == persona)


def run_zone(zone: str):
    """2-day run in `zone` (random faults off) with a sleeping business cell across UTC
    midnight and a residential outage across local midnight."""
    raw = copy.deepcopy(RAW)
    raw["run"]["timezone"] = zone
    raw["run"]["start_time"] = DAY0.isoformat()
    for f in raw["faults"]["random"].values():
        for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
            if k in f:
                f[k] = 0
    base = parse_scenario(raw)
    business, residential = first_cell(base, "business"), first_cell(base, "residential")

    tz = ZoneInfo(zone)
    run_start = DAY0.replace(tzinfo=tz).astimezone(UTC)
    utc_midnight = (run_start + timedelta(days=1)).replace(hour=0, minute=0)
    if utc_midnight - run_start >= timedelta(days=1):
        utc_midnight -= timedelta(days=1)  # the first UTC midnight inside run day 0
    utc_cross_local = utc_midnight.astimezone(tz).replace(tzinfo=None) - timedelta(minutes=30)
    raw["faults"]["enabled"] = True
    raw["faults"]["scheduled"] = [
        {"fault_id": "f-utc", "type": "sleeping_cell", "cell_id": business,
         "start": utc_cross_local.isoformat(), "duration_min": 90},
        {"fault_id": "f-local", "type": "cell_outage", "cell_id": residential,
         "start": (DAY0 + timedelta(hours=23, minutes=30)).isoformat(), "duration_min": 90},
    ]  # fmt: skip
    scn = parse_scenario(raw)
    w = CellRecords({business, residential}, run_start)
    run_simulation(
        scn,
        RunRequest("edges", "backfill", "max", 2),
        cfg_hash=config_hash(raw),
        validator=RecordValidator(REPO_ROOT / "schemas/pm-record.schema.json", mode="sample"),
        writer=w,
    )
    return scn, w, run_start, utc_midnight, {"f-utc": business, "f-local": residential}


@pytest.fixture(scope="module", params=["America/Los_Angeles", "Asia/Tokyo"])
def zone_run(request):
    return request.param, *run_zone(request.param)


def label_span(w: CellRecords, run_start: datetime, fid: str) -> tuple[int, int]:
    labs = {lab["phase"]: lab for lab in w.labels_seen if lab["fault_id"] == fid}
    assert set(labs) == {"start", "end"} and not labs["end"]["truncated"], fid
    return minute(run_start, labs["start"]["start"]), minute(run_start, labs["end"]["end"])


def test_faults_cross_the_intended_midnights(zone_run) -> None:
    zone, _, w, run_start, utc_midnight, _ = zone_run
    lo, hi = label_span(w, run_start, "f-utc")
    assert lo < minute(run_start, utc_midnight.isoformat()) < hi, zone
    assert minute(run_start, utc_midnight.isoformat()) not in (0, 1440), zone  # not a run day edge
    lo, hi = label_span(w, run_start, "f-local")
    assert lo < 1440 < hi, zone  # run day 0 -> day 1 (local midnight)


def test_counter_effects_match_the_labels_minute_by_minute(zone_run) -> None:
    """In [start - MARGIN, end + MARGIN): a minute shows the fault's signature in the DU and
    CU counters if and only if it is labelled (label span and active_faults of both records).
    Sleeping cell: no UEs, no RRC attempts, PRB at the idle floor, available. Outage: no UEs,
    no RRC attempts, no PRBs, unavailable. Outside: traffic, RRC attempts, available."""
    zone, scn, w, run_start, _, cells = zone_run
    for fid, cell in cells.items():
        floor_pct = 100 * scn.carriers[next(
            c.carrier for c in build_topology(scn).cells if c.cell_id == cell
        )].idle_prb_floor  # fmt: skip
        lo, hi = label_span(w, run_start, fid)
        for m in range(lo - MARGIN, hi + MARGIN):
            du, cu = w.du[(cell, m)], w.cu[(cell, m)]
            d, c = du["measurements"], cu["measurements"]
            where = (zone, fid, du["begin_time"])
            labelled = lo <= m < hi
            assert (fid in du.get("active_faults", ())) is labelled, where
            assert (fid in cu.get("active_faults", ())) is labelled, where
            if not labelled:
                assert d["DRB.MeanActiveUeDl"] > 0 and c["RRC.ConnEstabAtt"] > 0, where
                assert d["CellAvailNRCellDU"] == 100 and d["RRU.PrbDl"] > floor_pct, where
                continue
            assert d["DRB.MeanActiveUeDl"] == 0 and c["RRC.ConnEstabAtt"] == 0, where
            if fid == "f-utc":  # sleeping: on air, idle
                assert d["CellAvailNRCellDU"] == 100, where
                assert d["RRU.PrbDl"] == pytest.approx(floor_pct, abs=1e-9), where
            else:  # outage: off air
                assert d["CellAvailNRCellDU"] == 0 and d["RRU.PrbDl"] == 0, where
