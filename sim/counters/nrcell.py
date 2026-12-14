"""Build NRCellDU and NRCellCU PM records (schemas/pm-record.schema.json) from engine output.

Every counter name below must exist in pm.phase_v1_ran of the config; this is checked when the
builder is created, so a renamed or missing counter fails before any data is produced.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import numpy as np

from sim.config.models import Scenario
from sim.engine.model import CellMinutes
from sim.topology.build import Topology
from sim.traffic.generate import TrafficDay

DU_COUNTERS = (
    "RRU.PrbUsedDl",
    "RRU.PrbUsedUl",
    "RRU.PrbAvailDl",
    "RRU.PrbAvailUl",
    "RRU.PrbTotDl",
    "RRU.PrbTotUl",
    "DRB.UEThpDl",
    "DRB.UEThpUl",
    "DRB.MeanActiveUeDl",
    "TB.TotNbrDl",
    "TB.ErrTotNbrDl",
    "TB.ResidualErrNbrDl",
)
DU_DISTS = ("CARR.WBCQIDist",)
CU_COUNTERS = ("RRC.ConnMean", "RRC.ConnMax", "RRC.ConnEstabAtt", "RRC.ConnEstabSucc")
DU_VENDOR = ("VS.SinrAvgDb", "VS.ThpVolDl", "VS.ThpTimeDl", "VS.ThpVolUl", "VS.ThpTimeUl")
# Every measurement and vendor extension the simulator produces today. The config lists the full
# Phase-3 counter set with rollup rules; only these get rollup / KPI SQL (sim.tools.gen_sql).
PRODUCED = frozenset(DU_COUNTERS + DU_DISTS + CU_COUNTERS + DU_VENDOR)

# Units the formulas below produce; must match pm.phase_v1_ran exactly.
EXPECTED_UNITS = {
    "RRU.PrbUsedDl": "PRBs (mean)",
    "RRU.PrbUsedUl": "PRBs (mean)",
    "RRU.PrbAvailDl": "PRBs",
    "RRU.PrbAvailUl": "PRBs",
    "RRU.PrbTotDl": "%",
    "RRU.PrbTotUl": "%",
    "DRB.UEThpDl": "kbit/s",
    "DRB.UEThpUl": "kbit/s",
    "DRB.MeanActiveUeDl": "UEs",
    "TB.TotNbrDl": "TBs",
    "TB.ErrTotNbrDl": "TBs",
    "TB.ResidualErrNbrDl": "TBs",
    "CARR.WBCQIDist": "count per bin",
    "RRC.ConnMean": "connections",
    "RRC.ConnMax": "connections",
    "RRC.ConnEstabAtt": "attempts",
    "RRC.ConnEstabSucc": "successes",
}


def check_names_against_config(scn: Scenario) -> None:
    for cls_name, names in (
        ("NRCellDU", DU_COUNTERS + DU_DISTS),
        ("NRCellCU", CU_COUNTERS),
    ):
        for name in names:
            unit = scn.pm.measurement(cls_name, name).unit  # KeyError if not listed
            if unit != EXPECTED_UNITS[name]:
                raise ValueError(
                    f"{name}: config unit '{unit}' != produced '{EXPECTED_UNITS[name]}'"
                )
    vendor = {(v.object, v.name) for v in scn.pm.vendor_ext}
    for name in DU_VENDOR:
        if ("NRCellDU", name) not in vendor:
            raise ValueError(f"{name} is not listed in pm.vendor_ext for NRCellDU")
    # Every produced value needs a rollup rule (clickhouse/migrations/006_rollups.sql)
    for name in DU_COUNTERS + DU_DISTS + CU_COUNTERS + DU_VENDOR:
        if scn.pm.locate(name)[2].aggregation is None:
            raise ValueError(f"{name}: produced but has no 'aggregation' rule in the config")


def _iso(t) -> str:
    return t.isoformat()  # aware UTC -> 'YYYY-MM-DDTHH:MM:SS+00:00'


class RecordBuilder:
    def __init__(self, scn: Scenario, topo: Topology, run_id: str) -> None:
        check_names_against_config(scn)
        self._scn = scn
        self._topo = topo
        self._run_id = run_id
        self._gran = scn.pm.granularity_sec

    def day(self, t: TrafficDay, res: list[CellMinutes]) -> Iterator[list[dict[str, Any]]]:
        """Yield the day's records one ROP (minute) at a time: [DU, CU] for each cell, in order."""
        gran = timedelta(seconds=self._gran)
        begins = [_iso(b) for b in t.grid.begin_utc]
        ends = [_iso(b + gran) for b in t.grid.begin_utc]
        cols = [self._columns(c.carrier, r) for c, r in zip(self._topo.cells, res, strict=True)]
        static = [self._static(c) for c in self._topo.cells]
        for i in range(len(begins)):
            rop: list[dict[str, Any]] = []
            for (du_base, cu_base), col in zip(static, cols, strict=True):
                du = dict(du_base)
                du["begin_time"], du["end_time"] = begins[i], ends[i]
                du["measurements"] = {k: v[i] for k, v in col["du"].items()}
                du["vendor_ext"] = {k: v[i] for k, v in col["vendor"].items()}
                du["active_faults"] = []
                cu = dict(cu_base)
                cu["begin_time"], cu["end_time"] = begins[i], ends[i]
                cu["measurements"] = {k: v[i] for k, v in col["cu"].items()}
                cu["active_faults"] = []
                rop.append(du)
                rop.append(cu)
            yield rop

    def _static(self, c) -> tuple[dict[str, Any], dict[str, Any]]:
        common = {
            "granularity_sec": self._gran,
            "run_id": self._run_id,
            "seed": self._scn.run.seed,
            "gnb_id": c.gnb_id,
            "cell_id": c.cell_id,
            "persona": c.persona,
            "suspect": False,
        }
        du = {**common, "meas_obj_class": "NRCellDU", "meas_obj_ldn": c.du_ldn}
        cu = {**common, "meas_obj_class": "NRCellCU", "meas_obj_ldn": c.cu_ldn}
        return du, cu

    def _columns(self, carrier_name: str, r: CellMinutes) -> dict[str, dict[str, list]]:
        """Per-minute Python lists for each counter (rounded to the reporting precision)."""
        max_prb = self._scn.carriers[carrier_name].max_prb
        n = len(r.util_dl)
        avail = [max_prb] * n
        du = {
            "RRU.PrbUsedDl": np.round(r.util_dl * max_prb, 2).tolist(),
            "RRU.PrbUsedUl": np.round(r.util_ul * max_prb, 2).tolist(),
            "RRU.PrbAvailDl": avail,
            "RRU.PrbAvailUl": avail,
            "RRU.PrbTotDl": np.round(r.util_dl * 100.0, 2).tolist(),
            "RRU.PrbTotUl": np.round(r.util_ul * 100.0, 2).tolist(),
            "DRB.UEThpDl": np.round(r.ue_thp_dl_kbps, 1).tolist(),
            "DRB.UEThpUl": np.round(r.ue_thp_ul_kbps, 1).tolist(),
            "DRB.MeanActiveUeDl": np.round(r.active_ues, 2).tolist(),
            "TB.TotNbrDl": r.tb_tot_dl.tolist(),
            "TB.ErrTotNbrDl": r.tb_err_dl.tolist(),
            "TB.ResidualErrNbrDl": r.tb_resid_dl.tolist(),
            "CARR.WBCQIDist": r.cqi_counts.tolist(),
        }
        cu = {
            "RRC.ConnMean": np.round(r.conn_mean, 2).tolist(),
            "RRC.ConnMax": r.conn_max.tolist(),
            "RRC.ConnEstabAtt": r.estab_att.tolist(),
            "RRC.ConnEstabSucc": r.estab_succ.tolist(),
        }
        vendor = {
            "VS.SinrAvgDb": np.round(r.sinr_db, 1).tolist(),
            "VS.ThpVolDl": np.round(r.thp_vol_dl_kbit, 1).tolist(),
            "VS.ThpTimeDl": np.round(r.thp_time_dl_ms, 1).tolist(),
            "VS.ThpVolUl": np.round(r.thp_vol_ul_kbit, 1).tolist(),
            "VS.ThpTimeUl": np.round(r.thp_time_ul_ms, 1).tolist(),
        }
        return {"du": du, "cu": cu, "vendor": vendor}
