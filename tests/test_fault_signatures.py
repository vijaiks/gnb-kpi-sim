"""Fault signatures: each fault type moves its key counters in the expected direction compared
with the same run without faults (same seed, same day). One table per fault type.

Ops: "<" / ">" / "<=" / ">=" against the baseline (sum or mean over the fault window, from the
PM records), "=" equal to the baseline, "~" within 1 % of it, or a number: every value in the
window equals it.
"""

import copy
import json
from collections import defaultdict

import numpy as np
import pytest

from sim.config import parse_scenario
from sim.counters import RecordBuilder
from sim.pipeline import DayPipeline
from sim.topology import build_topology

from .conftest import REPO_ROOT

pytestmark = pytest.mark.slow  # full-day runs per fault type

RAW = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
DAY0 = "2026-01-05"  # Monday; run minute m = local 00:00 + m (PST, no DST change)

FAULTS = [
    {"fault_id": "f-out", "type": "cell_outage", "cell_id": "gnb1001-c010",
     "start": f"{DAY0}T10:00:00", "duration_min": 120},
    {"fault_id": "f-sleep", "type": "sleeping_cell", "cell_id": "gnb1002-c010",
     "start": f"{DAY0}T19:00:00", "duration_min": 120},
    {"fault_id": "f-intf", "type": "interference_spike", "cell_id": "gnb1002-c020",
     "start": f"{DAY0}T21:00:00", "duration_min": 60, "sinr_drop_db": 8},  # after f-sleep
    {"fault_id": "f-tn", "type": "transport_bottleneck", "gnb_id": 1001,
     "start": f"{DAY0}T14:00:00", "duration_min": 60, "capacity_cap_pct": 30},
]  # fmt: skip
WINDOWS = {"f-out": (600, 720), "f-sleep": (1140, 1260), "f-intf": (1260, 1320), "f-tn": (840, 900)}

# key counters per fault type: target cells, (outage / sleeping) their neighbours, and the
# target's gNB records (GNBCUUPFunction, PEE)
SIGNATURES = {
    "cell_outage": {
        "target": {
            "CellAvailNRCellDU": 0, "RRU.PrbDl": 0, "RRU.PrbAvailDl": 0, "RRU.PrbUsedDl": 0,
            "TB.TotNbrDl": 0, "TB.TotNbrUl": 0, "DRB.MeanActiveUeDl": 0, "RRC.ConnMean": 0,
            "RRC.ConnEstabAtt": 0, "VS.ThpVolDl": 0, "RRU.PrbTotDlDist": 0,
            "CARR.PDSCHMCSDist": 0, "MM.HoExeIntraReq": 0, "DRB.SessionTime": 0,
            "DRB.RelActNbr": ">",  # outage start: its active DRBs are released abnormally
        },
        "neighbours": {
            "RRU.PrbDl": ">",  # absorbed load
            "DRB.MeanActiveUeDl": ">",
            "VS.SinrAvgDb": ">",  # the outage cell no longer interferes
            "RRC.ReEstabAtt": ">",  # re-establishment burst from the outage cell's UEs
            "CellAvailNRCellDU": 100,
        },
        "gnb": {  # the target's gNB records (GNBCUUPFunction + PEE)
            "PEE.AvgPower": "<", "PEE.Energy": "<",  # the cell's radio unit at sleep power
        },
    },
    "sleeping_cell": {
        "target": {
            "CellAvailNRCellDU": 100, "RRU.PrbDl": 5.0, "DRB.MeanActiveUeDl": 0,
            "RRC.ConnEstabAtt": 0, "TB.TotNbrDl": 0, "VS.ThpVolDl": 0, "RRU.PrbAvailDl": 273,
        },
        "neighbours": {
            # nothing spills; under Little's law (L8) the lower interference shortens sessions
            "DRB.MeanActiveUeDl": "<=",
            "VS.SinrAvgDb": ">=",  # idle-level interference only
            "HO_SR": "<",  # handovers into the sleeping cell fail
            "CellAvailNRCellDU": 100,
        },
        "gnb": {"PEE.AvgPower": "<"},  # radio on at idle level, its traffic lost
    },
    "interference_spike": {
        "target": {
            "VS.SinrAvgDb": "<", "CQI": "<", "PDSCH_MCS": "<", "DL_BLER": ">",
            "DRB.UEThpDl": "<", "RRU.PrbDl": ">", "TB.ErrTotNbrDl": ">",
            "CellAvailNRCellDU": 100,
            # Little's law (L8): sessions last longer, and above the load cap they abandon
            "DRB.MeanActiveUeDl": ">", "RRC.ConnMean": ">", "DRB.RelActNbr": ">",
        },
        "gnb": {"PEE.AvgPower": ">"},  # more PRBs for the same traffic
    },
    "transport_bottleneck": {
        "target": {  # all 50 cells of the gNB
            "DRB.UEThpDl": "<", "RRU.PrbDl": "<", "VS.ThpVolDl": "<", "TB.TotNbrDl": "<",
            # same SINR: the cap is not radio. "~" (within 1 %), not "=": under Little's law the
            # longer sessions change the integer UE draws and so the neighbours' load (L7, L8)
            "VS.SinrAvgDb": "~", "CellAvailNRCellDU": 100,
            # Little's law (L8): sessions last longer, and above the load cap they abandon
            "DRB.MeanActiveUeDl": ">", "RRC.ConnMean": ">", "DRB.RelActNbr": ">",
        },
        "gnb": {
            "DRB.PdcpSduDelayDl": ">",  # the PDCP queue builds behind the capped transport
            "VS.PdcpSduNbrDl": "<", "PEE.AvgPower": "<",  # less served traffic
        },
    },
}  # fmt: skip


def scenario(faults, spillover=True):
    raw = copy.deepcopy(RAW)
    for f in raw["faults"]["random"].values():
        for k in ("rate_per_cell_per_day", "rate_per_gnb_per_day"):
            if k in f:
                f[k] = 0
    raw["faults"]["scheduled"] = copy.deepcopy(faults)
    raw["faults"]["enabled"] = bool(faults)
    if not spillover:
        raw["events"] = [e for e in raw["events"] if e["type"] != "spillover"]
    return parse_scenario(raw)


def records_day0(scn) -> dict[str, dict[str, np.ndarray]]:
    """cell_id -> counter -> (1440,) values (distributions: total count per minute); plus the
    derived 'CQI' / 'PDSCH_MCS' (mean index) and 'DL_BLER' (ErrTot / Tot)."""
    topo = build_topology(scn)
    day = DayPipeline(scn, topo).day(0)
    cols: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for rop in RecordBuilder(scn, topo, "sig").day(day.traffic, day.results, day.gnbs):
        for r in rop:
            c = cols[r.get("cell_id", f"gnb{r['gnb_id']}")]  # gNB: CU-UP and PEE together
            for k, v in {**r["measurements"], **r.get("vendor_ext", {})}.items():
                c[k].append(v)
    out = {}
    for cell, c in cols.items():
        arr = {k: np.asarray(v, dtype=float) for k, v in c.items()}
        if "CARR.WBCQIDist" not in arr:  # gNB records
            out[cell] = arr
            continue
        for name, key in (("CARR.WBCQIDist", "CQI"), ("CARR.PDSCHMCSDist", "PDSCH_MCS")):
            counts = arr[name]
            arr[key + "_n"] = counts.sum(axis=1)
            arr[key] = (counts * np.arange(counts.shape[1])).sum(axis=1)  # index sum
            arr[name] = counts.sum(axis=1)
        arr["RRU.PrbTotDlDist"] = arr["RRU.PrbTotDlDist"].sum(axis=1)
        arr["CARR.PUSCHMCSDist"] = arr["CARR.PUSCHMCSDist"].sum(axis=1)
        out[cell] = arr
    return out


@pytest.fixture(scope="module")
def runs():
    faulted = records_day0(scenario(FAULTS))
    base = records_day0(scenario([]))
    outage_instead = dict(
        FAULTS[0], cell_id="gnb1002-c010", fault_id="f-o2", start=f"{DAY0}T19:00:00"
    )
    no_spill = records_day0(scenario([outage_instead], spillover=False))
    return faulted, base, no_spill


def window_value(arr: dict[str, np.ndarray], name: str, lo: int, hi: int) -> float:
    if name in ("CQI", "PDSCH_MCS"):  # mean index over all reports / TBs in the window
        return arr[name][lo:hi].sum() / max(arr[name + "_n"][lo:hi].sum(), 1)
    if name == "HO_SR":
        return arr["MM.HoExeIntraSucc"][lo:hi].sum() / max(arr["MM.HoExeIntraReq"][lo:hi].sum(), 1)
    if name == "DL_BLER":
        return arr["TB.ErrTotNbrDl"][lo:hi].sum() / max(arr["TB.TotNbrDl"][lo:hi].sum(), 1)
    return float(arr[name][lo:hi].sum())


def check(op, name, cells, faulted, base, lo, hi) -> None:
    if not isinstance(op, str):
        for c in cells:
            assert (faulted[c][name][lo:hi] == op).all(), (name, c, op)
        return
    if name == "HO_SR":  # a rate over all cells together
        f, b = (
            sum(r[c]["MM.HoExeIntraSucc"][lo:hi].sum() for c in cells)
            / sum(r[c]["MM.HoExeIntraReq"][lo:hi].sum() for c in cells)
            for r in (faulted, base)
        )
    else:
        f = sum(window_value(faulted[c], name, lo, hi) for c in cells)
        b = sum(window_value(base[c], name, lo, hi) for c in cells)
    ok = {
        "<": f < b,
        ">": f > b,
        "<=": f <= b,
        ">=": f >= b,
        "=": f == pytest.approx(b, rel=1e-9),
        "~": f == pytest.approx(b, rel=1e-2),
    }
    assert ok[op], f"{name}: faulted {f} {op} baseline {b} fails on {cells[:3]}..."


def fault_cells(fid: str) -> list[str]:
    f = next(x for x in FAULTS if x["fault_id"] == fid)
    if "cell_id" in f:
        return [f["cell_id"]]
    return [f"gnb{f['gnb_id']}-c{i:03d}" for i in range(1, 51)]


def untouched(cells: list[str], lo: int) -> list[str]:
    """cells minus those within two hops of a cell fault that starts before minute lo: the
    target and its spillover neighbours have their own random path from the fault on, and
    their neighbours see that path as interference (SINR)."""
    touched = set()
    for f in FAULTS:
        if "cell_id" in f and WINDOWS[f["fault_id"]][0] < lo:
            hop1 = {f["cell_id"], *neighbours(f["cell_id"])}
            touched |= hop1 | {n for c in hop1 for n in neighbours(c)}
    return [c for c in cells if c not in touched]


def neighbours(cell_id: str) -> list[str]:
    topo = build_topology(scenario([]))
    return list(topo.by_id()[cell_id].neighbours)


@pytest.mark.parametrize(
    ("fid", "ftype"),
    [
        ("f-out", "cell_outage"),
        ("f-sleep", "sleeping_cell"),
        ("f-intf", "interference_spike"),
        ("f-tn", "transport_bottleneck"),
    ],
)
def test_fault_signature(runs, fid: str, ftype: str) -> None:
    faulted, base, _ = runs
    lo, hi = WINDOWS[fid]
    table = SIGNATURES[ftype]
    targets = fault_cells(fid)
    for name, op in table["target"].items():
        # "=": only cells no earlier fault touched. A fault changes the random path of the
        # cells it touches from its start on (L7), so after f-out those cells (and, through
        # interference, their neighbours) differ from the baseline even at the same mean load.
        cells = untouched(targets, lo) if op in ("=", "~") else targets
        check(op, name, cells, faulted, base, lo, hi)
    for name, op in table.get("neighbours", {}).items():
        check(op, name, neighbours(targets[0]), faulted, base, lo, hi)
    for name, op in table.get("gnb", {}).items():
        check(op, name, [targets[0].split("-")[0]], faulted, base, lo, hi)
    # before the first fault of the run the targets match the baseline exactly
    first = min(w[0] for w in WINDOWS.values())
    for c in targets:
        for name in ("RRU.PrbDl", "DRB.MeanActiveUeDl", "TB.TotNbrDl", "VS.SinrAvgDb"):
            assert np.array_equal(faulted[c][name][:first], base[c][name][:first])


def test_sleeping_cell_keeps_idle_level_interference(runs) -> None:
    """Same cell and window, no spillover: neighbours see more interference from a sleeping
    cell (idle common channels) than from a cell in outage (switched off)."""
    faulted, _, no_spill = runs
    lo, hi = WINDOWS["f-sleep"]
    nb = neighbours("gnb1002-c010")
    sleeping = np.mean([faulted[c]["VS.SinrAvgDb"][lo:hi].mean() for c in nb])
    outage = np.mean([no_spill[c]["VS.SinrAvgDb"][lo:hi].mean() for c in nb])
    assert sleeping < outage


def test_outage_shows_in_cell_availability_kpi_inputs(runs) -> None:
    faulted, _, _ = runs
    avail = faulted["gnb1001-c010"]["CellAvailNRCellDU"]
    assert avail.sum() / len(avail) == pytest.approx(100 * (1440 - 120) / 1440)


def test_gradual_degradation_is_a_slow_sinr_trend() -> None:
    """Engine SINR of the target = baseline - min(1.5 dB/day x elapsed, 9 dB), then recovery."""
    deg = [
        {
            "fault_id": "f-deg",
            "type": "gradual_degradation",
            "cell_id": "gnb1003-c005",
            "start": f"{DAY0}T06:00:00",
            "duration_min": 3 * 1440,
            "sinr_drift_db_per_day": 1.5,
        }
    ]
    a, b = scenario(deg), scenario([])
    topo = build_topology(a)
    pos = topo.by_id()["gnb1003-c005"].pos
    pa, pb = DayPipeline(a, topo), DayPipeline(b, topo)
    diff = np.concatenate([pa.day(d).results[pos].sinr_db - pb.day(d).results[pos].sinr_db
                           for d in range(5)])  # fmt: skip
    start, end = 360, 360 + 3 * 1440
    expected = np.zeros(5 * 1440)
    elapsed = np.arange(end - start) + 1
    expected[start:end] = -np.minimum(1.5 * elapsed / 1440, 9.0)
    np.testing.assert_allclose(diff, expected, atol=1e-9)
    daily = [diff[d * 1440 : (d + 1) * 1440].mean() for d in range(5)]
    assert daily[0] > daily[1] > daily[2]  # slow downward trend
    assert daily[3] > daily[2]  # the fault ends at 06:00 on day 3
    assert daily[4] == 0.0  # recovered after the fault
