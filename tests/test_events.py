"""Scenario events (stadium match, spillover) and fault effects on traffic (sim/faults/traffic)."""

import copy
import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from jsonschema import Draft202012Validator

from sim.config import parse_scenario
from sim.events import ScenarioEvents, crowd_multiplier, event_label
from sim.pipeline import DayPipeline
from sim.timeutil import load_zone, local_start_to_utc
from sim.topology import build_topology

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
EVENT_SCHEMA = json.loads((REPO_ROOT / "schemas/event-record.schema.json").read_text())
SATURDAY = "2026-01-10T00:00:00"  # day 0 of the runs below is a match day
STADIUM = [f"gnb1001-c{i:03d}" for i in range(43, 51)]  # dt-stadium: 30 + 12 + 1 .. 50


def scenario(mutate=None):
    raw = copy.deepcopy(RAW)
    if mutate:
        mutate(raw)
    return parse_scenario(raw)


def quiet(d):
    """No faults (random or scheduled), no events: the Phase 2 baseline."""
    d["faults"]["enabled"] = False
    d["events"] = []


def start_on_saturday(d):
    d["run"]["start_time"] = SATURDAY


def run_day0(scn):
    topo = build_topology(scn)
    return topo, DayPipeline(scn, topo).day(0)


def only_scheduled(d, faults):
    for f in d["faults"]["random"].values():
        f["rate_per_cell_per_day" if "rate_per_cell_per_day" in f else "rate_per_gnb_per_day"] = 0
    d["faults"]["scheduled"] = faults


# --- stadium match --------------------------------------------------------------------------


def test_stadium_matches_every_saturday_in_local_time() -> None:
    scn = scenario()
    topo = build_topology(scn)
    start = local_start_to_utc(scn.run.start_time, scn.run.timezone)
    ev = ScenarioEvents(scn, topo, start)
    occs = ev.crowd_occurrences(0, 90 * 1440)
    assert len(occs) == 13  # Saturdays 2026-01-10 .. 2026-04-04
    assert occs[0].occurrence_id == "ev-stadium-match-20260110"
    for o in occs:
        assert o.end_min - o.start_min == 240 and o.cells == tuple(STADIUM)
        loc = (start + timedelta(minutes=o.start_min)).astimezone(load_zone(scn.run.timezone))
        assert (loc.weekday(), loc.hour, loc.minute) == (5, 18, 0)  # also across the DST change


def test_crowd_multiplier_ramps_up_and_down() -> None:
    scn = scenario(start_on_saturday)
    topo = build_topology(scn)
    ev = ScenarioEvents(scn, topo, local_start_to_utc(scn.run.start_time, scn.run.timezone))
    occ = ev.crowd_occurrences(0, 1440)[0]
    s = occ.start_min
    m = crowd_multiplier(occ, np.arange(1440))
    assert m[s - 1] == 1.0 and m[occ.end_min] == 1.0
    assert m[s] == pytest.approx(1 + 5 / 45) and m[s + 44] == pytest.approx(6.0)
    assert (m[s + 44 : occ.end_min - 44] == 6.0).all()
    assert m[occ.end_min - 1] == pytest.approx(1 + 5 / 45)
    assert np.allclose(m[s : occ.end_min], m[s : occ.end_min][::-1])  # symmetric ramps
    assert (m[s : occ.end_min] > 1).all()  # an effect in every labelled minute


def test_match_multiplies_only_stadium_cells() -> None:
    topo, base = run_day0(scenario(lambda d: (quiet(d), start_on_saturday(d))))

    def events_only(d):
        start_on_saturday(d)
        d["faults"]["enabled"] = False

    _, day = run_day0(scenario(events_only))
    occ = day.crowd[0]
    m = crowd_multiplier(occ, np.arange(1440))
    for c in topo.cells:
        want = base.traffic.offered_dl_mbps[c.pos] * (m if c.cell_id in STADIUM else 1.0)
        assert np.array_equal(day.traffic.offered_dl_mbps[c.pos], want), c.cell_id
        assert np.array_equal(
            day.traffic.active_ues[c.pos],
            base.traffic.active_ues[c.pos] * (m if c.cell_id in STADIUM else 1.0),
        )
    # the busy stadium cells use more PRBs during the match
    p = topo.by_id()[STADIUM[0]].pos
    sl = slice(occ.start_min + 60, occ.end_min - 60)
    assert day.results[p].util_dl[sl].mean() > 2 * base.results[p].util_dl[sl].mean()


def test_stadium_labels() -> None:
    scn = scenario(start_on_saturday)
    topo = build_topology(scn)
    start = local_start_to_utc(scn.run.start_time, scn.run.timezone)
    occ = ScenarioEvents(scn, topo, start).crowd_occurrences(0, 1440)[0]
    v = Draft202012Validator(EVENT_SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER)
    now = datetime(2026, 4, 1, tzinfo=UTC)
    for phase in ("start", "end"):
        lab = event_label(occ, phase, run_id="r", topo=topo, run_start_utc=start, published_at=now)
        v.validate(lab)
        assert lab["type"] == "scenario_event" and lab["source"] == "recurring"
        assert lab["scenario"] == {
            "event_id": "stadium-match",
            "kind": "stadium_match",
            "parent_fault_id": None,
        }
        assert lab["fault_id"] == "ev-stadium-match-20260110"
        assert lab["start"] == "2026-01-11T02:00:00+00:00"  # 18:00 PST
        assert lab["end"] == "2026-01-11T06:00:00+00:00"
        assert lab["target_dns"] == [
            dn for cid in STADIUM for dn in (topo.by_id()[cid].du_ldn, topo.by_id()[cid].cu_ldn)
        ]
        assert lab["params"] == {"load_multiplier": 6.0, "ramp_minutes": 45.0}


# --- outage spillover -----------------------------------------------------------------------

OUTAGES = [
    # business cell at its weekday-like busy time; two neighbouring outages share headroom
    {"fault_id": "f-a", "type": "cell_outage", "cell_id": "gnb1001-c010",
     "start": "2026-01-10T10:00:00", "duration_min": 120},
    {"fault_id": "f-b", "type": "cell_outage", "cell_id": "gnb1001-c011",
     "start": "2026-01-10T11:00:00", "duration_min": 120},
    # stadium cell during the match
    {"fault_id": "f-c", "type": "cell_outage", "cell_id": "gnb1001-c045",
     "start": "2026-01-10T19:00:00", "duration_min": 120},
    # two neighbouring stadium cells during the match: their shared neighbours fill up
    {"fault_id": "f-d", "type": "cell_outage", "cell_id": "gnb1001-c048",
     "start": "2026-01-10T18:20:00", "duration_min": 100},
    {"fault_id": "f-e", "type": "cell_outage", "cell_id": "gnb1001-c049",
     "start": "2026-01-10T18:30:00", "duration_min": 100},
    # sleeping neighbour of f-a: not eligible to absorb
    {"fault_id": "f-s", "type": "sleeping_cell", "cell_id": "gnb1001-c009",
     "start": "2026-01-10T10:30:00", "duration_min": 60},
]  # fmt: skip


@pytest.fixture(scope="module")
def outage_day():
    def mutate(d):
        start_on_saturday(d)
        only_scheduled(d, copy.deepcopy(OUTAGES))

    scn = scenario(mutate)
    topo, day = run_day0(scn)
    _, base = run_day0(scenario(lambda d: (mutate(d), quiet(d))))
    _, events_only = run_day0(
        scenario(lambda d: (mutate(d), d["faults"].__setitem__("enabled", False)))
    )
    return scn, topo, day, base, events_only


def test_spillover_conserves_load_per_outage_minute(outage_day) -> None:
    scn, topo, day, _, events_only = outage_day
    assert {s.fault_id for s in day.spills} == {"f-a", "f-b", "f-c", "f-d", "f-e"}
    for s in day.spills:
        offered = events_only.traffic.offered_dl_mbps[s.cell_pos, s.lo : s.hi]
        served = day.traffic.offered_dl_mbps[s.cell_pos, s.lo : s.hi]
        assert np.array_equal(s.offered_dl, offered)
        assert (served == 0).all()
        np.testing.assert_allclose(served + s.absorbed_dl.sum(0) + s.lost_dl, offered, rtol=1e-12)
        np.testing.assert_allclose(
            s.absorbed_ues.sum(0) + s.lost_ues, s.offered_ues, rtol=1e-12, atol=1e-12
        )
        # never more than absorb_share of the offered load is absorbed
        assert (s.absorbed_dl.sum(0) <= scn.spillover_share * offered * (1 + 1e-12)).all()
        assert (s.lost_dl >= -1e-9).all()


def test_absorbed_load_is_capped_by_neighbour_capacity(outage_day) -> None:
    scn, topo, day, _, events_only = outage_day
    eng = DayPipeline(scn, topo).engine  # same radios as the run
    capped = False
    absorbed_total = np.zeros_like(day.traffic.offered_dl_mbps)
    for s in day.spills:
        for k, j in enumerate(s.nbr_pos):
            absorbed_total[j, s.lo : s.hi] += s.absorbed_dl[k]
    for j in {j for s in day.spills for j in s.nbr_pos}:
        usable = eng.nominal_capacity_dl(
            j, day.faults.sinr_drop_db[j], day.faults.capacity_cap[j]
        ) * (1 - eng.idle_floors[j])
        own = events_only.traffic.offered_dl_mbps[j]
        headroom = np.maximum(usable - own, 0)
        assert (absorbed_total[j] <= headroom * (1 + 1e-12) + 1e-12).all()
        capped |= bool(((absorbed_total[j] > 0) & np.isclose(absorbed_total[j], headroom)).any())
    assert capped, "at least one neighbour must hit its capacity in this scenario"


def test_shared_neighbour_headroom_is_split_pro_rata(outage_day) -> None:
    """f-d and f-e overlap and share neighbours: when a shared neighbour is full, both get the
    same fraction of their request (not first-come)."""
    _, _, day, _, _ = outage_day
    a = next(s for s in day.spills if s.fault_id == "f-d")
    b = next(s for s in day.spills if s.fault_id == "f-e")
    shared = set(a.nbr_pos) & set(b.nbr_pos)
    assert shared
    checked = 0
    for j in shared:
        ka, kb = a.nbr_pos.index(j), b.nbr_pos.index(j)
        for t in range(b.lo, a.hi):  # day minutes where both outages are active
            ra, rb = a.requested_dl[ka, t - a.lo], b.requested_dl[kb, t - b.lo]
            xa, xb = a.absorbed_dl[ka, t - a.lo], b.absorbed_dl[kb, t - b.lo]
            if ra > 0 and rb > 0 and xa < ra:  # capped
                assert xa / ra == pytest.approx(xb / rb, rel=1e-12)
                checked += xa > 0  # a partial share, not just a full neighbour
    assert checked > 0, "needs a shared neighbour with some, but not enough, headroom"


def test_ineligible_neighbours_absorb_nothing(outage_day) -> None:
    _, topo, day, _, _ = outage_day
    by_id = topo.by_id()
    s_a = next(s for s in day.spills if s.fault_id == "f-a")
    sleeping, other_outage = by_id["gnb1001-c009"].pos, by_id["gnb1001-c011"].pos
    k_sleep, k_out = s_a.nbr_pos.index(sleeping), s_a.nbr_pos.index(other_outage)
    sleep_span = slice(30, 90)  # f-s: 10:30-11:30, f-a starts 10:00
    out_span = slice(60, 120)  # f-b starts 11:00
    assert (s_a.absorbed_dl[k_sleep, sleep_span] == 0).all()
    assert (s_a.absorbed_dl[k_out, out_span] == 0).all()
    assert (s_a.absorbed_dl[k_sleep, :30] > 0).any()  # eligible before it fell asleep


def test_sleeping_cell_traffic_is_lost_not_spilled(outage_day) -> None:
    _, topo, day, _, events_only = outage_day
    p = topo.by_id()["gnb1001-c009"].pos
    lo = next(sp.lo for sp in day.faults.cell_spans[p] if sp.fault_id == "f-s")
    assert (day.traffic.offered_dl_mbps[p, lo : lo + 60] == 0).all()
    assert (day.traffic.active_ues[p, lo : lo + 60] == 0).all()
    assert "f-s" not in {s.fault_id for s in day.spills}
    # outside the outages, the neighbours of the sleeping cell carry their own load only
    nbrs = [topo.by_id()[n].pos for n in topo.by_id()["gnb1001-c009"].neighbours]
    spill_targets = {j for s in day.spills for j in s.nbr_pos}
    for j in set(nbrs) - spill_targets:
        assert np.array_equal(
            day.traffic.offered_dl_mbps[j], events_only.traffic.offered_dl_mbps[j]
        )


def test_event_multiplier_applies_before_the_outage(outage_day) -> None:
    """Outage on a stadium cell during a match: the spilled load is the match load."""
    _, topo, day, base, _ = outage_day
    s_c = next(s for s in day.spills if s.fault_id == "f-c")
    occ = day.crowd[0]
    m = crowd_multiplier(occ, np.arange(s_c.lo, s_c.hi))
    assert (m > 1).all()  # the outage lies inside the match
    want = base.traffic.offered_dl_mbps[s_c.cell_pos, s_c.lo : s_c.hi] * m
    np.testing.assert_array_equal(s_c.offered_dl, want)
    assert (day.traffic.offered_dl_mbps[s_c.cell_pos, s_c.lo : s_c.hi] == 0).all()


def test_spillover_labels(outage_day) -> None:
    scn, topo, day, _, _ = outage_day
    start = local_start_to_utc(scn.run.start_time, scn.run.timezone)
    v = Draft202012Validator(EVENT_SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER)
    now = datetime(2026, 4, 1, tzinfo=UTC)
    assert [o.parent_fault_id for o in day.spill_events] == ["f-a", "f-b", "f-d", "f-e", "f-c"]
    for o in day.spill_events:
        lab = event_label(o, "start", run_id="r", topo=topo, run_start_utc=start, published_at=now)
        v.validate(lab)
        fault = next(f for f in day.faults.faults if f.fault_id == o.parent_fault_id)
        nbrs = topo.by_id()[fault.cells[0]].neighbours
        assert lab["fault_id"] == f"ev-spill-{fault.fault_id}"
        assert lab["scenario"]["kind"] == "spillover" and lab["source"] == "derived"
        assert lab["target_dns"] == [
            dn for n in nbrs for dn in (topo.by_id()[n].du_ldn, topo.by_id()[n].cu_ldn)
        ]
        assert (o.start_min, o.end_min) == (fault.start_min, fault.end_min)
        assert lab["params"] == {"absorb_share": 0.7}


def test_no_spillover_event_means_no_absorption() -> None:
    def mutate(d):
        start_on_saturday(d)
        only_scheduled(d, copy.deepcopy(OUTAGES[:1]))
        d["events"] = [e for e in d["events"] if e["type"] != "spillover"]

    _, day = run_day0(scenario(mutate))
    (s,) = day.spills
    assert (s.absorbed_dl == 0).all() and np.array_equal(s.lost_dl, s.offered_dl)
    assert day.spill_events == ()
