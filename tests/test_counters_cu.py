"""NRCellCU counters and handovers (sim/engine/cu.py): invariants, targets, outage bursts."""

import copy
import dataclasses
import json

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.engine.cu import Handovers, handovers, outage_bursts
from sim.engine.day import InvariantError, check_handover_balance, check_invariants
from sim.pipeline import DayPipeline
from sim.topology import build_topology

from .conftest import REPO_ROOT

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
DAY0 = "2026-01-05"
FAULTS = [
    {"fault_id": "f-out", "type": "cell_outage", "cell_id": "gnb1001-c010",
     "start": f"{DAY0}T10:00:00", "duration_min": 120},
    {"fault_id": "f-sleep", "type": "sleeping_cell", "cell_id": "gnb1002-c010",
     "start": f"{DAY0}T19:00:00", "duration_min": 120},
]  # fmt: skip


def scenario(faults):
    raw = copy.deepcopy(RAW)
    for f in raw["faults"]["random"].values():
        for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
            if k in f:
                f[k] = 0
    raw["faults"]["scheduled"] = copy.deepcopy(faults)
    raw["faults"]["enabled"] = bool(faults)
    return parse_scenario(raw)


@pytest.fixture(scope="module")
def day():
    scn = scenario(FAULTS)
    topo = build_topology(scn)
    return scn, topo, DayPipeline(scn, topo).day(0)


def test_cu_invariants(day) -> None:
    _, _, d = day
    for r in d.results:
        c = r.cu
        assert (c.uecntx_succ <= c.uecntx_att).all() and (c.drb_succ <= c.drb_att).all()
        assert (c.ho_intra_succ <= c.ho_intra_req).all()
        assert (c.ho_inter_succ <= c.ho_inter_req).all()
        assert (c.reestab_succ_with + c.reestab_succ_without <= c.reestab_att).all()
        assert np.array_equal(c.rach_ded, np.rint(c.ho_in_cfra / 60))
        assert (c.uecntx_att <= r.estab_succ).all()  # UE context follows RRC setup
    out = sum(r.cu.ho_intra_req for r in d.results)
    inc = sum(r.cu.ho_in_intra for r in d.results)
    assert np.array_equal(out, inc) and out.sum() > 0  # every minute


def test_outage_cell_is_never_a_target_and_sleeping_target_fails(day) -> None:
    _, topo, d = day
    by_id = topo.by_id()
    out_pos, sleep_pos = by_id["gnb1001-c010"].pos, by_id["gnb1002-c010"].pos
    assert d.results[out_pos].cu.ho_in_intra[600:720].sum() == 0
    assert d.results[sleep_pos].cu.ho_in_intra[1140:1260].sum() > 0  # still chosen ...
    # ... and every handover to it fails: the neighbours' failures in the window include them
    nbrs = [by_id[n].pos for n in by_id["gnb1002-c010"].neighbours]
    fails = sum(
        (d.results[j].cu.ho_intra_req - d.results[j].cu.ho_intra_succ)[1140:1260].sum()
        for j in nbrs
    )
    assert fails >= d.results[sleep_pos].cu.ho_in_intra[1140:1260].sum()


def test_handover_rate_follows_persona_mobility(day) -> None:
    scn, topo, d = day
    per_conn = {}
    for c in topo.cells:
        r = d.results[c.pos]
        mob = scn.personas[c.persona].mobility
        att = r.cu.ho_intra_req.sum() + r.cu.ho_inter_req.sum()
        per_conn.setdefault(mob, []).append(att / r.conn_mean.sum())
    rate = scn.engine.model.ho_rate_per_conn_hour
    for mob, xs in per_conn.items():
        # attempts per connected-UE-minute ~ rate / 60 (intra lost only when no target)
        assert np.mean(xs) == pytest.approx(rate[mob] / 60, rel=0.05), mob
    inter = sum(r.cu.ho_inter_req.sum() for r in d.results)
    total = inter + sum(r.cu.ho_intra_req.sum() for r in d.results)
    assert inter / total == pytest.approx(scn.engine.model.ho_inter_gnb_share, rel=0.05)


def test_outage_start_bursts(day) -> None:
    scn, topo, d = day
    m = scn.engine.model
    base = DayPipeline(scenario([]), build_topology(scenario([]))).day(0)
    by_id = topo.by_id()
    o = by_id["gnb1001-c010"].pos
    # abnormal releases at the outage start minute: the DRBs of the UEs active (sampled, L7)
    # in the minute before it went down
    pre_active = d.ue_traffic.active_ues[o, 599]
    assert d.results[o].cu.drb_rel_act[600] == int(np.rint(pre_active * m.drbs_per_context))
    assert d.results[o].cu.drb_rel_act[601:720].sum() == 0  # nothing left to release
    # re-establishments on the neighbours, split equally (deterministic part)
    total = int(np.rint(m.reestab_outage_share * pre_active * d.ue_traffic.conn_ratio[o, 599]))
    nbrs = [by_id[n].pos for n in by_id["gnb1001-c010"].neighbours]
    burst = sum(
        d.results[j].cu.reestab_att[600] - base.results[j].cu.reestab_att[600] for j in nbrs
    )
    assert abs(burst - total) <= 10  # minus the neighbours' own Poisson noise difference
    assert total > 100


def test_outage_bursts_skip_unavailable_neighbours() -> None:
    from sim.config.models import ModelConfig
    from sim.faults.model import Fault

    f = Fault("f", "cell_outage", 1, ("a",), 5, 10, (), "scheduled")
    pre_active = np.full((4, 20), 10.0)
    outage = np.zeros((4, 20), dtype=bool)
    sleeping = np.zeros((4, 20), dtype=bool)
    outage[0, 5:10] = True
    sleeping[2, :] = True  # neighbour 2 cannot take re-establishments
    m = ModelConfig()
    rel, reest = outage_bursts(
        [f], 0, pre_active, pre_active * 2, [[1, 2, 3]], outage, sleeping, {"a": 0}, m
    )
    assert rel[0, 5] == 12 and rel.sum() == 12  # 10 active x 1.2 DRBs
    assert reest[:, 5].tolist() == [0, 6, 0, 6]  # 0.6 x 20 connected = 12 over 2 neighbours
    assert reest.sum() == 12


def test_cu_invariant_violations_are_caught(day) -> None:
    _, _, d = day
    r = d.results[5]
    c = r.cu
    bad = [
        ("ho_intra_succ", c.ho_intra_req + 1, "MM.HoExeIntra"),
        ("drb_succ", c.drb_att + 1, "DRB.Estab"),
        ("uecntx_succ", c.uecntx_att + 1, "UECNTX"),
        ("reestab_succ_with", c.reestab_att + 1, "ReEstab"),
        ("rach_ded", c.rach_ded + 1, "PreambleDedCell"),
    ]
    for field, value, msg in bad:
        broken = dataclasses.replace(r, cu=dataclasses.replace(c, **{field: value}))
        with pytest.raises(InvariantError, match=msg):
            check_invariants("c", broken, r.active_ues)
    shifted = dataclasses.replace(c, ho_in_intra=c.ho_in_intra + 1)
    with pytest.raises(InvariantError, match="incoming"):
        check_handover_balance([dataclasses.replace(r, cu=shifted)])


def test_handovers_are_deterministic_per_seed() -> None:
    from sim.config.models import ModelConfig

    m = ModelConfig()
    conn = np.full((3, 30), 500.0)
    args = (conn, np.full((3, 30), 10.0), np.full((3, 30), 0.5), [[1, 2], [0, 2], [0, 1]])
    flags = (np.zeros((3, 30), bool), np.zeros((3, 30), bool), np.full(3, 0.1))

    def run(seed: int) -> Handovers:
        rngs = [np.random.default_rng([seed, i]) for i in range(3)]
        return handovers(*args, *flags, m, rngs)

    a, b, c = run(1), run(1), run(2)
    assert all(np.array_equal(getattr(a, f), getattr(b, f)) for f in a.__dataclass_fields__)
    assert not np.array_equal(a.intra_req, c.intra_req)


def test_rach_standard_counters_are_rounded_vendor_counts(day) -> None:
    """RACH.Preamble*Cell (spec: integer per-second mean) = rint(VS.RACH.Preamble*CellCnt / 60)."""
    from sim.counters.nrcell import RecordBuilder

    scn, topo, d = day
    seen = dict.fromkeys(("A", "B", "Ded"), 0)
    for i, rop in enumerate(RecordBuilder(scn, topo, "rach").day(d.traffic, d.results, d.gnbs)):
        if i % 60:  # one ROP per hour is enough
            continue
        for rec in rop:
            if rec["meas_obj_class"] != "NRCellDU":
                continue
            for g in seen:
                cnt = rec["vendor_ext"][f"VS.RACH.Preamble{g}CellCnt"]
                assert isinstance(cnt, int) and cnt >= 0
                assert rec["measurements"][f"RACH.Preamble{g}Cell"] == round(cnt / 60)
                seen[g] += cnt
    assert all(v > 0 for v in seen.values()), seen  # the raw counts are non-zero
