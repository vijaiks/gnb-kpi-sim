"""Regression: with faults and scenario events disabled, the Phase 2 counters are unchanged.

The golden values in tests/data/phase2_checksums.json pin the Phase 2 counters of the first days
with faults and events off. They were first produced at the Phase 2 merge (PR #3 in the
development repo), with renamed counters mapped to their Phase 3 names
(TB.ErrTotalNbrDl -> TB.ErrTotNbrDl, RRU.PrbTotDl/Ul -> RRU.PrbDl/Ul), and regenerated once
for v0.1.0 when active UEs became integer per-second samples (ASSUMPTIONS.md L7), which
changes every counter that depends on them.
Run with engine.active_ues = "traffic" (the v0.2.0 model): it guards that the switch off
reproduces v0.2.0. Little's law (ASSUMPTIONS.md L8, on in scenario 1 from v0.3.0) changes
active and connected UEs and everything that follows them.
New Phase 3 counters and the gNB records (GNBCUUPFunction, PEE) are excluded from the hash;
the new counters draw from their own RNG streams.
"""

import copy
import hashlib
import json

import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.pipeline import DayPipeline
from sim.topology import build_topology

from .conftest import REPO_ROOT

pytestmark = pytest.mark.slow  # multi-day runs against the Phase 2 checksums

GOLDEN = json.loads((REPO_ROOT / "tests/data/phase2_checksums.json").read_text())
PHASE2_NAMES = frozenset(
    {
        "RRU.PrbUsedDl", "RRU.PrbUsedUl", "RRU.PrbAvailDl", "RRU.PrbAvailUl", "RRU.PrbDl",
        "RRU.PrbUl", "DRB.UEThpDl", "DRB.UEThpUl", "DRB.MeanActiveUeDl", "TB.TotNbrDl",
        "TB.ErrTotNbrDl", "TB.ResidualErrNbrDl", "CARR.WBCQIDist", "RRC.ConnMean",
        "RRC.ConnMax", "RRC.ConnEstabAtt", "RRC.ConnEstabSucc", "VS.SinrAvgDb", "VS.ThpVolDl",
        "VS.ThpTimeDl", "VS.ThpVolUl", "VS.ThpTimeUl",
    }
)  # fmt: skip
DAYS = 6  # Monday .. first stadium Saturday


def day_hashes(scn, days: int) -> list[str]:
    topo = build_topology(scn)
    pipeline = DayPipeline(scn, topo)
    rb = RecordBuilder(scn, topo, "p2")
    out = []
    for _ in range(days):
        d = pipeline.day(len(out))
        h = hashlib.sha256()
        for rop in rb.day(d.traffic, d.results, d.gnbs):
            for r in rop:
                if r["meas_obj_class"] not in ("NRCellDU", "NRCellCU"):
                    continue  # Phase 2 had cell records only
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
    raw["engine"]["active_ues"] = "traffic"
    assert day_hashes(parse_scenario(raw), DAYS) == GOLDEN["day_sha256"][:DAYS]
