"""ran.event.v1 labels during a run (sim/labels.py) and active_faults in the PM records."""

import copy
import json
from datetime import datetime

import pytest

from sim.config import config_hash, parse_scenario
from sim.output import NullWriter, RecordValidator
from sim.run import RunRequest, run_simulation

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
DAY0 = "2026-01-05"  # Monday; run minute m = local 00:00 + m (PST)
EXTRA = [
    {"fault_id": "f-out", "type": "cell_outage", "cell_id": "gnb1001-c010",
     "start": f"{DAY0}T10:00:00", "duration_min": 120},
    {"fault_id": "f-night", "type": "interference_spike", "cell_id": "gnb1003-c004",
     "start": f"{DAY0}T23:00:00", "duration_min": 180, "sinr_drop_db": 6},  # crosses midnight
    {"fault_id": "f-tn", "type": "transport_bottleneck", "gnb_id": 1002,
     "start": f"{DAY0}T14:00:00", "duration_min": 60, "capacity_cap_pct": 40},
]  # fmt: skip


def scenario(random_faults: bool = True):
    raw = copy.deepcopy(RAW)
    raw["faults"]["enabled"] = True
    raw["faults"]["scheduled"] = copy.deepcopy(EXTRA)
    if not random_faults:
        for f in raw["faults"]["random"].values():
            for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
                if k in f:
                    f[k] = 0
    return raw, parse_scenario(raw)


class CapturingWriter(NullWriter):
    """Keeps every label and (dn, begin_time, fault_id) of every record with active faults;
    can stop the run after a number of ROPs."""

    def __init__(self, stop=None, stop_after_rops: int | None = None, per_rop: int = 306):
        super().__init__()
        self.labels_seen: list[dict] = []
        self.active: set[tuple[str, str, str]] = set()
        self.classes_with_faults: set[str] = set()
        self._stop, self._after, self._per_rop = stop, stop_after_rops, per_rop

    def write(self, records):
        for r in records:
            for fid in r.get("active_faults", ()):
                self.active.add((r["meas_obj_ldn"], r["begin_time"], fid))
                self.classes_with_faults.add(r["meas_obj_class"])
        n = super().write(records)
        if self._stop is not None and self.rows >= self._after * self._per_rop:
            self._stop.set()
        return n

    def write_events(self, labels):
        self.labels_seen.extend(labels)
        return super().write_events(labels)


def run(raw, scn, days, writer, stop=None, batch_minutes=60):
    return run_simulation(
        scn,
        RunRequest("lbl", "backfill", "max", days),
        cfg_hash=config_hash(raw),
        validator=RecordValidator(REPO_ROOT / "schemas/pm-record.schema.json", mode="sample"),
        writer=writer,
        stop=stop,
        batch_minutes=batch_minutes,
    )


def minute_of(start_utc: datetime, iso: str) -> int:
    return int((datetime.fromisoformat(iso) - start_utc).total_seconds() // 60)


@pytest.fixture(scope="module")
def two_days():
    raw, scn = scenario()
    w = CapturingWriter()
    summary = run(raw, scn, 2, w)
    return scn, w, summary


def test_every_record_lists_exactly_the_faults_whose_labels_target_it(two_days) -> None:
    """Output-level: active_faults of each record == ids of the fault labels active in its ROP
    whose target_dns include its DN (both directions, every record of the run)."""
    _, w, summary = two_days
    starts = {lab["fault_id"]: lab for lab in w.labels_seen if lab["phase"] == "start"}
    ends = {lab["fault_id"]: lab for lab in w.labels_seen if lab["phase"] == "end"}
    assert starts.keys() == ends.keys()  # every started label is closed
    t0 = datetime.fromisoformat(min(lab["start"] for lab in starts.values()))
    run_start = datetime.fromisoformat("2026-01-05T08:00:00+00:00")
    assert t0 >= run_start
    expected = set()
    for fid, lab in starts.items():
        if lab["type"] == "scenario_event":
            continue  # context only, never in active_faults (E4)
        lo, hi = minute_of(run_start, lab["start"]), minute_of(run_start, ends[fid]["end"])
        for m in range(max(lo, 0), min(hi, summary.rops)):
            begin = datetime.fromtimestamp(run_start.timestamp() + 60 * m, run_start.tzinfo)
            for dn in lab["target_dns"]:
                expected.add((dn, begin.isoformat(), fid))
    assert w.active == expected
    assert {"f-out", "f-night", "f-tn"} <= {fid for _, _, fid in w.active}
    assert w.classes_with_faults == {"NRCellDU", "NRCellCU", "GNBCUUPFunction"}  # never PEE
    random_ids = {fid for fid in starts if fid.startswith("fr-")}
    assert len(random_ids) > 5  # random faults at the configured rates are covered too


def test_labels_pair_up_and_carry_the_applied_spans(two_days) -> None:
    _, w, summary = two_days
    assert summary.labels == len(w.labels_seen) == w.labels
    by_id: dict[str, list[dict]] = {}
    for lab in w.labels_seen:
        by_id.setdefault(lab["fault_id"], []).append(lab)
    for fid, labs in by_id.items():
        assert [x["phase"] for x in labs] == ["start", "end"], fid  # once each, in order
        assert labs[0]["end"] == labs[1]["end"] or labs[1]["truncated"], fid
    night = by_id["f-night"]
    assert (night[0]["start"], night[1]["end"]) == (
        "2026-01-06T07:00:00+00:00",  # 23:00 PST
        "2026-01-06T10:00:00+00:00",  # 02:00 PST next day: one pair across midnight
    )
    assert not night[1]["truncated"]
    spill = by_id["ev-spill-f-out"]
    assert spill[0]["scenario"]["parent_fault_id"] == "f-out"


def test_stopping_mid_fault_truncates_the_end_label_at_the_stop_time() -> None:
    import threading

    raw, scn = scenario(random_faults=False)
    stop = threading.Event()
    w = CapturingWriter(stop=stop, stop_after_rops=630)  # f-out runs over minutes 600..720
    summary = run(raw, scn, 1, w, stop=stop, batch_minutes=1)
    assert summary.status == "stopped" and summary.rops == 630
    ends = {lab["fault_id"]: lab for lab in w.labels_seen if lab["phase"] == "end"}
    stop_time = "2026-01-05T18:30:00+00:00"  # run start 08:00 UTC + 630 min
    for fid in ("f-out", "ev-spill-f-out"):
        assert ends[fid]["truncated"] is True, fid
        assert ends[fid]["end"] == stop_time, fid
    # f-tn (14:00 local = minute 840) never started: no labels at all
    assert "f-tn" not in {lab["fault_id"] for lab in w.labels_seen}
    # the last PM record carrying f-out is the ROP just before the stop time
    last = max(b for dn, b, fid in w.active if fid == "f-out")
    assert last == "2026-01-05T18:29:00+00:00"


def test_label_builders_refuse_a_stop_outside_the_fault() -> None:
    from sim.faults import fault_label
    from sim.faults.model import Fault
    from sim.topology import build_topology

    _, scn = scenario(random_faults=False)
    topo = build_topology(scn)
    f = Fault("f", "cell_outage", 1001, ("gnb1001-c001",), 10, 20, (), "scheduled")
    kw = {"run_id": "r", "topo": topo, "run_start_utc": datetime.fromisoformat(
        "2026-01-05T08:00:00+00:00"), "published_at": datetime.fromisoformat(
        "2026-01-05T08:00:00+00:00")}  # fmt: skip
    assert fault_label(f, "end", stop_min=15, **kw)["truncated"] is True
    assert fault_label(f, "end", **kw)["truncated"] is False
    for bad in (10, 20, 25):
        with pytest.raises(ValueError, match="not inside"):
            fault_label(f, "end", stop_min=bad, **kw)
    with pytest.raises(ValueError, match="not inside"):
        fault_label(f, "start", stop_min=15, **kw)


def test_tracker_orders_ends_first_and_ends_at_the_stop_minute_normally() -> None:
    from types import SimpleNamespace

    from sim.faults.model import Fault
    from sim.labels import LabelTracker
    from sim.topology import build_topology

    _, scn = scenario(random_faults=False)
    topo = build_topology(scn)
    a = Fault("a", "cell_outage", 1001, ("gnb1001-c001",), 5, 10, (), "scheduled")
    b = Fault("b", "sleeping_cell", 1001, ("gnb1001-c001",), 10, 1500, (), "scheduled")
    c = Fault("c", "cell_outage", 1001, ("gnb1001-c002",), 1450, 1460, (), "scheduled")
    t = LabelTracker("r", topo, datetime.fromisoformat("2026-01-05T08:00:00+00:00"))
    day = lambda *fs: SimpleNamespace(faults=SimpleNamespace(faults=fs), crowd=(), spill_events=())  # noqa: E731
    t.add_day(day(a, b))
    got = [(lab["fault_id"], lab["phase"]) for m in range(0, 1440) for lab in t.at(m)]
    assert got == [("a", "start"), ("a", "end"), ("b", "start")]  # at minute 10: end, then start
    t.add_day(day(b, c))  # b is carried over: listed again, not restarted
    got = [(lab["fault_id"], lab["phase"]) for m in range(1440, 1500) for lab in t.at(m)]
    assert got == [("c", "start"), ("c", "end")]
    end = t.finish(1500)  # the run stops exactly at b's end: a normal end label
    assert [(x["fault_id"], x["truncated"]) for x in end] == [("b", False)]
    assert t.finish(1500) == [] and t.published == 6
