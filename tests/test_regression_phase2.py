"""Regression: with faults and scenario events disabled, the Phase 2 counters are unchanged.

The golden values in tests/data/phase2_checksums.json were produced by the same hash on main at
the Phase 2 merge (6f2216c), with TB.ErrTotalNbrDl mapped to its Phase 3 name TB.ErrTotNbrDl.
New Phase 3 counters are excluded from the hash; they draw from their own RNG streams.
"""

import copy
import hashlib
import json

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.engine import Engine
from sim.topology import build_topology
from sim.traffic import TrafficGenerator

from .conftest import REPO_ROOT

GOLDEN = json.loads((REPO_ROOT / "tests/data/phase2_checksums.json").read_text())
PHASE2_NAMES = frozenset(
    {
        "RRU.PrbUsedDl", "RRU.PrbUsedUl", "RRU.PrbAvailDl", "RRU.PrbAvailUl", "RRU.PrbTotDl",
        "RRU.PrbTotUl", "DRB.UEThpDl", "DRB.UEThpUl", "DRB.MeanActiveUeDl", "TB.TotNbrDl",
        "TB.ErrTotNbrDl", "TB.ResidualErrNbrDl", "CARR.WBCQIDist", "RRC.ConnMean",
        "RRC.ConnMax", "RRC.ConnEstabAtt", "RRC.ConnEstabSucc", "VS.SinrAvgDb", "VS.ThpVolDl",
        "VS.ThpTimeDl", "VS.ThpVolUl", "VS.ThpTimeUl",
    }
)  # fmt: skip
DAYS = 6  # Monday .. first stadium Saturday


def day_hashes(scn, days: int) -> list[str]:
    topo = build_topology(scn)
    tg, eng = TrafficGenerator(scn, topo), Engine(scn, topo)
    rb = RecordBuilder(scn, topo, "p2")
    out = []
    for _ in range(days):
        t = tg.day(len(out))
        h = hashlib.sha256()
        for rop in rb.day(t, eng.day(t)):
            for r in rop:
                vals = {**r["measurements"], **r.get("vendor_ext", {})}
                vals = {k: v for k, v in vals.items() if k in PHASE2_NAMES}
                h.update(
                    json.dumps([r["meas_obj_ldn"], r["begin_time"], vals], sort_keys=True).encode()
                )
        out.append(h.hexdigest())
    return out


def test_phase2_counters_unchanged_without_faults_and_events() -> None:
    raw = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
    raw = copy.deepcopy(raw)
    raw["faults"]["enabled"] = False
    raw["events"] = []
    assert day_hashes(parse_scenario(raw), DAYS) == GOLDEN["day_sha256"][:DAYS]
