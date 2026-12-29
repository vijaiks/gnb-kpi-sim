"""NRCellRelation measurements (ASSUMPTIONS.md C31, C32): per-relation MM.HoExeIntraReq /
MM.HoExeIntraSucc in the `relations` array of each NRCellCU record.

- The relations split the cell's own totals and are made of the same random draws, so adding
  them changes no other value (also checked over a whole day by the golden `pm_base` digest).
- Toward a cell with a sleeping_cell fault every handover fails; a cell in energy-saving sleep
  gets no handover attempts at all.
- Relation variation (C32) is off in the scenario: on, it changes only MM.HoExeIntraSucc.
"""

from __future__ import annotations

import copy
import json

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.output.validate import schema_validator
from sim.pipeline import DayPipeline
from sim.topology import build_topology
from sim.topology.variation import relation_fail_base

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
DAY0 = "2026-01-05"  # Monday; run minute m = local 00:00 + m
SLEEPER = "gnb1001-c010"  # sleeping_cell fault, local 10:00-12:00 (minutes 600-720)
ES_CELL = "gnb1001-c020"  # energy-saving sleep, minutes 600-720
WINDOW = (600, 720)
ROPS = 90  # records compared minute by minute (from minute 600)


def scenario(raw: dict | None = None, *, variation: bool | None = None, relations: bool = True):
    raw = copy.deepcopy(raw or RAW)
    for f in raw["faults"]["random"].values():
        for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
            if k in f:
                f[k] = 0
    raw["faults"]["enabled"] = True
    raw["faults"]["scheduled"] = [
        {"fault_id": "f-sleep", "type": "sleeping_cell", "cell_id": SLEEPER,
         "start": f"{DAY0}T10:00:00", "duration_min": 120},
    ]  # fmt: skip
    if variation is not None:
        raw["engine"]["relation_variation"]["enabled"] = variation
    if not relations:
        del raw["pm"]["phase_v1_ran"]["NRCellRelation"]
    return parse_scenario(raw)


def run_day(scn):
    topo = build_topology(scn)
    es = np.zeros((len(topo.cells), 1440), dtype=bool)
    es[topo.by_id()[ES_CELL].pos, WINDOW[0] : WINDOW[1]] = True
    day = DayPipeline(scn, topo).day(0, es_sleep=es)
    return topo, day


def records(scn, topo, day, start: int = WINDOW[0], n: int = ROPS) -> list[list[dict]]:
    it = RecordBuilder(scn, topo, "rel").day(day.traffic, day.results, day.gnbs, day.faults, start)
    return [next(it) for _ in range(n)]


@pytest.fixture(scope="module")
def base():
    """Relation variation off: the per-relation rates are the cell's (the P5.0 a model)."""
    scn = scenario(variation=False)
    topo, day = run_day(scn)
    return scn, topo, day


# --- config -----------------------------------------------------------------------------------


def test_relation_measurements_are_nrcellcu_measurements_with_a_dn_format() -> None:
    scn = scenario()
    assert [m.name for m in scn.pm.relation_measurements] == [
        "MM.HoExeIntraReq",
        "MM.HoExeIntraSucc",
    ]
    assert "NRCellRelation" not in scn.pm.record_classes
    assert scn.pm.locate("MM.HoExeIntraReq")[0] == "NRCellCU"  # the cell counter, not the relation

    def broken(edit) -> str:
        raw = copy.deepcopy(RAW)
        edit(raw["pm"])
        with pytest.raises(ValueError) as e:
            parse_scenario(raw)
        return str(e.value)

    assert "needs pm.dn_format.NRCellRelation" in broken(
        lambda p: p["dn_format"].pop("NRCellRelation")
    )
    assert "{target_index}" in broken(
        lambda p: p["dn_format"].update(
            NRCellRelation="ManagedElement=gnb{gnb_id},NRCellCU={index}"
        )
    )
    rel = lambda p: p["phase_v1_ran"]["NRCellRelation"]  # noqa: E731
    assert "is not an NRCellCU measurement" in broken(lambda p: rel(p)[0].update(name="MM.HoExeX"))
    assert "clause and unit must match" in broken(lambda p: rel(p)[0].update(clause="5.1.1.6.1.7"))


def test_relation_variation_is_on_in_the_scenario_and_drawn_per_relation() -> None:
    assert parse_scenario(RAW).engine.relation_variation.enabled
    off = scenario(variation=False)
    assert relation_fail_base(off, build_topology(off)) is None
    on = scenario()
    topo = build_topology(on)
    a, b = relation_fail_base(on, topo), relation_fail_base(on, topo)
    assert a is not None and b is not None
    assert [len(x) for x in a] == [len(c.neighbours) for c in topo.cells]
    assert all(np.array_equal(x, y) for x, y in zip(a, b, strict=True))  # from the seed only
    rates = np.concatenate(a)
    cfg = on.engine.relation_variation
    problem = rates >= cfg.problem_fail_min
    assert 0 < problem.sum() < 0.05 * len(rates)  # about 1 % of 1190 relations
    assert (rates[problem] <= cfg.problem_fail_max).all()
    assert np.median(rates[~problem]) == pytest.approx(on.engine.model.ho_fail_base, rel=0.3)


# --- engine and records -----------------------------------------------------------------------


def test_relations_split_the_cell_totals(base) -> None:
    _, topo, day = base
    for c, r in zip(topo.cells, day.results, strict=True):
        cu = r.cu
        assert cu.ho_rel_req.shape == (len(c.neighbours), 1440)
        assert np.array_equal(cu.ho_rel_req.sum(axis=0), cu.ho_intra_req)
        assert np.array_equal(cu.ho_rel_succ.sum(axis=0), cu.ho_intra_succ)
        assert (cu.ho_rel_succ <= cu.ho_rel_req).all()


def incoming(topo, day, target: str) -> tuple[np.ndarray, np.ndarray]:
    """Req and Succ per minute over every relation that points at `target`."""
    req = np.zeros(1440, dtype=np.int64)
    succ = np.zeros(1440, dtype=np.int64)
    for c, r in zip(topo.cells, day.results, strict=True):
        for k, n in enumerate(c.neighbours):
            if n == target:
                req += r.cu.ho_rel_req[k]
                succ += r.cu.ho_rel_succ[k]
    return req, succ


def test_every_handover_toward_a_sleeping_cell_fails(base) -> None:
    _, topo, day = base
    req, succ = incoming(topo, day, SLEEPER)
    lo, hi = WINDOW
    assert req[lo:hi].sum() > 100  # neighbours keep trying (busy hours, business cells)
    assert succ[lo:hi].sum() == 0
    assert succ[:lo].sum() > 0.9 * req[:lo].sum()  # healthy before the fault


def test_a_cell_in_energy_saving_sleep_gets_no_handover_attempts(base) -> None:
    _, topo, day = base
    req, _ = incoming(topo, day, ES_CELL)
    lo, hi = WINDOW
    assert req[lo:hi].sum() == 0
    assert req[:lo].sum() > 0


def test_nrcellcu_records_carry_one_relation_per_neighbour(base) -> None:
    scn, topo, day = base
    validator = schema_validator(
        json.loads((REPO_ROOT / "schemas/pm-record.schema.json").read_text())
    )
    index = topo.by_id()
    rops = records(scn, topo, day)
    cells = {c.cu_ldn: (c, r) for c, r in zip(topo.cells, day.results, strict=True)}
    for i, rop in enumerate(rops):
        minute = WINDOW[0] + i
        for rec in rop:
            if rec["meas_obj_class"] != "NRCellCU":
                assert "relations" not in rec
                continue
            c, r = cells[rec["meas_obj_ldn"]]
            want = [
                f"{c.cu_ldn},NRCellRelation={index[n].index}" for n in c.neighbours
            ]  # the adjacent cell's index in the same gNB
            assert [x["meas_obj_ldn"] for x in rec["relations"]] == want
            assert [x["measurements"]["MM.HoExeIntraReq"] for x in rec["relations"]] == (
                r.cu.ho_rel_req[:, minute].tolist()
            )
            assert [x["measurements"]["MM.HoExeIntraSucc"] for x in rec["relations"]] == (
                r.cu.ho_rel_succ[:, minute].tolist()
            )
            if i % 30 == 0:
                validator.validate(rec)


def test_relations_change_no_other_value(base) -> None:
    """Same seed without NRCellRelation in the config: every record is the same apart from
    the relations array (the golden check does this for a whole day: pm_base)."""
    scn, topo, day = base
    scn0 = scenario(variation=False, relations=False)
    topo0, day0 = run_day(scn0)
    with_rel, without = records(scn, topo, day), records(scn0, topo0, day0)
    for a, b in zip(with_rel, without, strict=True):
        assert [{k: v for k, v in r.items() if k != "relations"} for r in a] == b
        assert not any("relations" in r for r in b)


def test_relation_variation_changes_only_handover_successes(base) -> None:
    scn, topo, day = base
    scn1 = scenario()
    topo1, day1 = run_day(scn1)
    for r0, r1 in zip(day.results, day1.results, strict=True):
        assert np.array_equal(r0.cu.ho_rel_req, r1.cu.ho_rel_req)
        assert np.array_equal(r0.cu.ho_in_cfra, r1.cu.ho_in_cfra)
    changed = set()
    for a, b in zip(records(scn, topo, day), records(scn1, topo1, day1), strict=True):
        for x, y in zip(a, b, strict=True):
            for k in x["measurements"]:
                if x["measurements"][k] != y["measurements"][k]:
                    changed.add((x["meas_obj_class"], k))
            assert x.get("vendor_ext") == y.get("vendor_ext")
    assert changed == {("NRCellCU", "MM.HoExeIntraSucc")}
    # problem relations fail much more often than the rest over the day
    rates = relation_fail_base(scn1, topo1)
    assert rates is not None
    req = np.concatenate([r.cu.ho_rel_req.sum(axis=1) for r in day1.results])
    succ = np.concatenate([r.cu.ho_rel_succ.sum(axis=1) for r in day1.results])
    problem = np.concatenate(rates) >= scn1.engine.relation_variation.problem_fail_min
    busy = problem & (req >= 50)
    assert busy.any()
    assert ((1 - succ[busy] / req[busy]) > 0.2).all()
    assert 1 - succ[~problem].sum() / req[~problem].sum() < 0.05
