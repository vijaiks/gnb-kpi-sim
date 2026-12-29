"""Build PM records (schemas/pm-record.schema.json) from engine output: NRCellDU and NRCellCU
per cell, GNBCUUPFunction and PEE per gNB. NRCellRelation measurements (one per neighbour
relation, when pm.phase_v1_ran lists the class) travel in the `relations` array of their
NRCellCU record (ASSUMPTIONS.md C31).

Every counter name below must exist in pm.phase_v1_ran of the config; this is checked when the
builder is created, so a renamed or missing counter fails before any data is produced.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import numpy as np

from sim.config.models import Scenario
from sim.engine.gnb import GnbMinutes
from sim.engine.model import CellMinutes
from sim.faults.apply import DayFaults, Span
from sim.topology.build import Topology
from sim.traffic.generate import TrafficDay

DU_COUNTERS = (
    "RRU.PrbUsedDl",
    "RRU.PrbUsedUl",
    "RRU.PrbAvailDl",
    "RRU.PrbAvailUl",
    "RRU.PrbDl",
    "RRU.PrbUl",
    "DRB.UEThpDl",
    "DRB.UEThpUl",
    "DRB.MeanActiveUeDl",
    "TB.TotNbrDl",
    "TB.ErrTotNbrDl",
    "TB.ResidualErrNbrDl",
    # Phase 3
    "DRB.MaxActiveUeDl",
    "DRB.MeanActiveUeUl",
    "DRB.MaxActiveUeUl",
    "DRB.RlcSduDelayDl",
    "DRB.AirIfDelayDl",
    "TB.TotNbrUl",
    "TB.ErrTotNbrUl",
    "TB.ResidualErrNbrUl",
    "RACH.PreambleACell",
    "RACH.PreambleBCell",
    "RACH.PreambleDedCell",
    "CellAvailNRCellDU",
)
DU_DISTS = ("CARR.WBCQIDist", "RRU.PrbTotDlDist", "CARR.PDSCHMCSDist", "CARR.PUSCHMCSDist")
CU_COUNTERS = ("RRC.ConnMean", "RRC.ConnMax", "RRC.ConnEstabAtt", "RRC.ConnEstabSucc")
# Phase 3 NRCellCU counters: name -> CellCu field (sim/engine/cu.py)
CU_FIELDS = {
    "UECNTX.ConnEstabAtt": "uecntx_att",
    "UECNTX.ConnEstabSucc": "uecntx_succ",
    "DRB.EstabAtt": "drb_att",
    "DRB.EstabSucc": "drb_succ",
    "DRB.RelActNbr": "drb_rel_act",
    "DRB.SessionTime": "drb_session_s",
    "RRC.ReEstabAtt": "reestab_att",
    "RRC.ReEstabSuccWithUeContext": "reestab_succ_with",
    "RRC.ReEstabSuccWithoutUeContext": "reestab_succ_without",
    "MM.HoExeIntraReq": "ho_intra_req",
    "MM.HoExeIntraSucc": "ho_intra_succ",
    "MM.HoExeInterReq": "ho_inter_req",
    "MM.HoExeInterSucc": "ho_inter_succ",
    "DRB.PdcpSduVolumeDL": "pdcp_vol_dl_mbit",
    "DRB.PdcpSduVolumeUL": "pdcp_vol_ul_mbit",
}
CU_COUNTERS += tuple(CU_FIELDS)
# NRCellRelation measurements: name -> CellCu field of shape (relations, minutes)
REL_FIELDS = {"MM.HoExeIntraReq": "ho_rel_req", "MM.HoExeIntraSucc": "ho_rel_succ"}
CUUP_COUNTERS = ("DRB.PdcpSduDelayDl",)
CUUP_VENDOR = ("VS.PdcpSduNbrDl",)
PEE_COUNTERS = ("PEE.AvgPower", "PEE.MinPower", "PEE.MaxPower", "PEE.Energy")
DU_VENDOR = ("VS.SinrAvgDb", "VS.ThpVolDl", "VS.ThpTimeDl", "VS.ThpVolUl", "VS.ThpTimeUl")
# Raw preamble counts per ROP behind the integer per-second means RACH.Preamble*Cell
DU_VENDOR += ("VS.RACH.PreambleACellCnt", "VS.RACH.PreambleBCellCnt", "VS.RACH.PreambleDedCellCnt")
# Every measurement and vendor extension the simulator produces today. The config lists the full
# Phase-3 counter set with rollup rules; only these get rollup / KPI SQL (sim.tools.gen_sql).
# Reported only in ROPs where it is above 0 (a run without energy-saving sleep never has it)
DU_VENDOR_SPARSE = ("VS.EsSleepTime",)
PRODUCED = frozenset(
    DU_COUNTERS
    + DU_DISTS
    + CU_COUNTERS
    + DU_VENDOR
    + DU_VENDOR_SPARSE
    + CUUP_COUNTERS
    + CUUP_VENDOR
    + PEE_COUNTERS
)

# Units the formulas below produce; must match pm.phase_v1_ran exactly.
EXPECTED_UNITS = {
    "RRU.PrbUsedDl": "PRBs (mean)",
    "RRU.PrbUsedUl": "PRBs (mean)",
    "RRU.PrbAvailDl": "PRBs",
    "RRU.PrbAvailUl": "PRBs",
    "RRU.PrbDl": "%",
    "RRU.PrbUl": "%",
    "DRB.UEThpDl": "kbit/s",
    "DRB.UEThpUl": "kbit/s",
    "DRB.MeanActiveUeDl": "UEs",
    "TB.TotNbrDl": "TBs",
    "TB.ErrTotNbrDl": "TBs",
    "TB.ResidualErrNbrDl": "TBs",
    "CARR.WBCQIDist": "count per bin",
    "DRB.MaxActiveUeDl": "UEs",
    "DRB.MeanActiveUeUl": "UEs",
    "DRB.MaxActiveUeUl": "UEs",
    "DRB.RlcSduDelayDl": "0.1 ms",
    "DRB.AirIfDelayDl": "0.1 ms",
    "TB.TotNbrUl": "TBs",
    "TB.ErrTotNbrUl": "TBs",
    "TB.ResidualErrNbrUl": "TBs",
    "RACH.PreambleACell": "preambles/s (mean)",
    "RACH.PreambleBCell": "preambles/s (mean)",
    "CellAvailNRCellDU": "%",
    "RRU.PrbTotDlDist": "count per bin",
    "CARR.PDSCHMCSDist": "count per bin",
    "CARR.PUSCHMCSDist": "count per bin",
    "RRC.ConnMean": "connections",
    "RRC.ConnMax": "connections",
    "RRC.ConnEstabAtt": "attempts",
    "RRC.ConnEstabSucc": "successes",
    "UECNTX.ConnEstabAtt": "attempts",
    "UECNTX.ConnEstabSucc": "successes",
    "DRB.EstabAtt": "DRBs",
    "DRB.EstabSucc": "DRBs",
    "DRB.RelActNbr": "DRBs",
    "DRB.SessionTime": "s",
    "RRC.ReEstabAtt": "attempts",
    "RRC.ReEstabSuccWithUeContext": "successes",
    "RRC.ReEstabSuccWithoutUeContext": "successes",
    "MM.HoExeIntraReq": "handovers",
    "MM.HoExeIntraSucc": "handovers",
    "MM.HoExeInterReq": "handovers",
    "MM.HoExeInterSucc": "handovers",
    "DRB.PdcpSduVolumeDL": "Mbit",
    "DRB.PdcpSduVolumeUL": "Mbit",
    "RACH.PreambleDedCell": "preambles/s (mean)",
    "DRB.PdcpSduDelayDl": "0.1 ms",
    "PEE.AvgPower": "W",
    "PEE.MinPower": "W",
    "PEE.MaxPower": "W",
    "PEE.Energy": "kWh",
}


def check_names_against_config(scn: Scenario) -> None:
    for cls_name, names in (
        ("NRCellDU", DU_COUNTERS + DU_DISTS),
        ("NRCellCU", CU_COUNTERS),
        ("GNBCUUPFunction", CUUP_COUNTERS),
        ("PEE", PEE_COUNTERS),
    ):
        for name in names:
            unit = scn.pm.measurement(cls_name, name).unit  # KeyError if not listed
            if unit != EXPECTED_UNITS[name]:
                raise ValueError(
                    f"{name}: config unit '{unit}' != produced '{EXPECTED_UNITS[name]}'"
                )
    for m in scn.pm.relation_measurements:
        if m.name not in REL_FIELDS:
            raise ValueError(f"NRCellRelation.{m.name}: listed in the config but not produced")
        if m.unit != EXPECTED_UNITS[m.name]:
            raise ValueError(f"NRCellRelation.{m.name}: config unit '{m.unit}' != produced")
    for name in DU_DISTS:
        if scn.pm.measurement("NRCellDU", name).bin_count is None:
            raise ValueError(f"{name}: no bin_count in the config")
    vendor = {(v.object, v.name) for v in scn.pm.vendor_ext}
    for cls_name, names in (
        ("NRCellDU", DU_VENDOR + DU_VENDOR_SPARSE),
        ("GNBCUUPFunction", CUUP_VENDOR),
    ):
        for name in names:
            if (cls_name, name) not in vendor:
                raise ValueError(f"{name} is not listed in pm.vendor_ext for {cls_name}")
    # Every produced value needs a rollup rule (clickhouse/migrations/006_rollups.sql)
    for name in sorted(PRODUCED):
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
        self._rel_names = [m.name for m in scn.pm.relation_measurements]
        index = topo.by_id()
        fmt = scn.pm.dn_format.NRCellRelation
        # DNs of each cell's relations, in neighbour order (empty when relations are off)
        self._rel_dns = [
            [
                fmt.format(gnb_id=c.gnb_id, index=c.index, target_index=index[n].index)
                for n in c.neighbours
            ]
            if self._rel_names and fmt is not None
            else []
            for c in topo.cells
        ]

    def day(
        self,
        t: TrafficDay,
        res: list[CellMinutes],
        gnbs: list[GnbMinutes],
        faults: DayFaults | None = None,
        start: int = 0,
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield the day's records one ROP (minute) at a time, from minute `start` of the day:
        [DU, CU] for each cell, in order, then [CU-UP, PEE] for each gNB in config order
        (2 x cells + 2 x gNBs records).

        active_faults (ASSUMPTIONS.md F4): the ids of the day's faults active in the ROP that
        target the object directly: cell spans on the cell's DU and CU records, transport spans
        on the gNB's CU-UP record; PEE records list none. faults None: no faults."""
        if [g.gnb_id for g in gnbs] != [g.gnb_id for g in self._scn.gnbs]:
            raise ValueError("gNB results must cover every gNB of the config, in config order")
        gran = timedelta(seconds=self._gran)
        begins = [_iso(b) for b in t.grid.begin_utc]
        ends = [_iso(b + gran) for b in t.grid.begin_utc]
        cols = [self._columns(c.carrier, r) for c, r in zip(self._topo.cells, res, strict=True)]
        rels = [self._relations(r, dns) for r, dns in zip(res, self._rel_dns, strict=True)]
        static = [self._static(c) for c in self._topo.cells]
        gnb_static = [self._gnb_static(g.gnb_id) for g in gnbs]
        gnb_cols = [self._gnb_columns(g) for g in gnbs]
        no_spans: tuple[Span, ...] = ()
        cell_spans = faults.cell_spans if faults is not None else [no_spans] * len(static)
        gnb_spans = [faults.gnb_spans.get(g.gnb_id, no_spans) if faults else no_spans for g in gnbs]
        es_s = [None if r.es_sleep is None else r.es_sleep.tolist() for r in res]
        for i in range(start, len(begins)):
            rop: list[dict[str, Any]] = []
            for (du_base, cu_base), col, spans, es, rel in zip(
                static, cols, cell_spans, es_s, rels, strict=True
            ):
                active = [s.fault_id for s in spans if s.lo <= i < s.hi]
                du = dict(du_base)
                du["begin_time"], du["end_time"] = begins[i], ends[i]
                du["measurements"] = {k: v[i] for k, v in col["du"].items()}
                du["vendor_ext"] = {k: v[i] for k, v in col["vendor"].items()}
                if es is not None and es[i]:  # energy-saving sleep for the whole ROP
                    du["vendor_ext"]["VS.EsSleepTime"] = self._gran
                du["active_faults"] = active
                cu = dict(cu_base)
                cu["begin_time"], cu["end_time"] = begins[i], ends[i]
                cu["measurements"] = {k: v[i] for k, v in col["cu"].items()}
                if rel:
                    cu["relations"] = [
                        {"meas_obj_ldn": dn, "measurements": {k: v[i] for k, v in ms.items()}}
                        for dn, ms in rel
                    ]
                cu["active_faults"] = list(active)
                rop.append(du)
                rop.append(cu)
            for (cuup_base, pee_base), col, spans in zip(
                gnb_static, gnb_cols, gnb_spans, strict=True
            ):
                cuup = dict(cuup_base)
                cuup["begin_time"], cuup["end_time"] = begins[i], ends[i]
                delay = col["delay"][i]
                # no SDUs in the ROP: the mean delay is undefined, so it is not reported
                cuup["measurements"] = {} if delay is None else {"DRB.PdcpSduDelayDl": delay}
                cuup["vendor_ext"] = {"VS.PdcpSduNbrDl": col["sdus"][i]}
                cuup["active_faults"] = [s.fault_id for s in spans if s.lo <= i < s.hi]
                pee = dict(pee_base)
                pee["begin_time"], pee["end_time"] = begins[i], ends[i]
                pee["measurements"] = {k: v[i] for k, v in col["pee"].items()}
                pee["active_faults"] = []  # PEE records never list faults (F4)
                rop.append(cuup)
                rop.append(pee)
            yield rop

    def _relations(self, r: CellMinutes, dns: list[str]) -> list[tuple[str, dict[str, list]]]:
        """(relation DN, name -> per-minute values) per relation, in neighbour order."""
        if not dns:
            return []
        assert r.cu is not None
        arrays = {name: getattr(r.cu, REL_FIELDS[name]) for name in self._rel_names}
        return [(dn, {n: a[k].tolist() for n, a in arrays.items()}) for k, dn in enumerate(dns)]

    def _gnb_static(self, gnb_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        dn = self._scn.pm.dn_format
        common = {
            "granularity_sec": self._gran,
            "run_id": self._run_id,
            "seed": self._scn.run.seed,
            "gnb_id": gnb_id,
            "suspect": False,
        }
        cuup = {
            **common,
            "meas_obj_class": "GNBCUUPFunction",
            "meas_obj_ldn": dn.GNBCUUPFunction.format(gnb_id=gnb_id),
        }
        pee = {**common, "meas_obj_class": "PEE", "meas_obj_ldn": dn.PEE.format(gnb_id=gnb_id)}
        return cuup, pee

    @staticmethod
    def _gnb_columns(g: GnbMinutes) -> dict[str, Any]:
        return {
            "delay": [None if np.isnan(x) else x for x in g.pdcp_delay.tolist()],
            "sdus": g.pdcp_sdus.tolist(),
            "pee": {
                "PEE.AvgPower": g.power_avg.tolist(),
                "PEE.MinPower": g.power_min.tolist(),
                "PEE.MaxPower": g.power_max.tolist(),
                "PEE.Energy": g.energy_kwh.tolist(),
            },
        }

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
        if r.cu is None:
            raise ValueError("engine output without CU counters: use Engine.day, not simulate_cell")
        max_prb = self._scn.carriers[carrier_name].max_prb
        avail = np.where(r.outage, 0, max_prb).tolist()  # no PRBs while out of service
        du = {
            "RRU.PrbUsedDl": np.round(r.util_dl * max_prb, 2).tolist(),
            "RRU.PrbUsedUl": np.round(r.util_ul * max_prb, 2).tolist(),
            "RRU.PrbAvailDl": avail,
            "RRU.PrbAvailUl": avail,
            "RRU.PrbDl": np.round(r.util_dl * 100.0, 2).tolist(),
            "RRU.PrbUl": np.round(r.util_ul * 100.0, 2).tolist(),
            "DRB.UEThpDl": np.round(r.ue_thp_dl_kbps, 1).tolist(),
            "DRB.UEThpUl": np.round(r.ue_thp_ul_kbps, 1).tolist(),
            "DRB.MeanActiveUeDl": np.round(r.active_ues, 2).tolist(),
            "TB.TotNbrDl": r.tb_tot_dl.tolist(),
            "TB.ErrTotNbrDl": r.tb_err_dl.tolist(),
            "TB.ResidualErrNbrDl": r.tb_resid_dl.tolist(),
            "CARR.WBCQIDist": r.cqi_counts.tolist(),
            "DRB.MaxActiveUeDl": r.max_active_dl.tolist(),
            "DRB.MeanActiveUeUl": np.round(r.active_ues_ul, 2).tolist(),
            "DRB.MaxActiveUeUl": r.max_active_ul.tolist(),
            "DRB.RlcSduDelayDl": np.round(r.rlc_delay, 1).tolist(),
            "DRB.AirIfDelayDl": np.round(r.air_if_delay, 1).tolist(),
            "TB.TotNbrUl": r.tb_tot_ul.tolist(),
            "TB.ErrTotNbrUl": r.tb_err_ul.tolist(),
            "TB.ResidualErrNbrUl": r.tb_resid_ul.tolist(),
            "RACH.PreambleACell": r.rach_a.tolist(),
            "RACH.PreambleBCell": r.rach_b.tolist(),
            "RACH.PreambleDedCell": r.cu.rach_ded.tolist(),
            "CellAvailNRCellDU": r.cell_avail_pct.tolist(),
            "RRU.PrbTotDlDist": r.prb_dist.tolist(),
            "CARR.PDSCHMCSDist": r.pdsch_mcs.tolist(),
            "CARR.PUSCHMCSDist": r.pusch_mcs.tolist(),
        }
        cu = {
            "RRC.ConnMean": np.round(r.conn_mean, 2).tolist(),
            "RRC.ConnMax": r.conn_max.tolist(),
            "RRC.ConnEstabAtt": r.estab_att.tolist(),
            "RRC.ConnEstabSucc": r.estab_succ.tolist(),
            **{name: getattr(r.cu, f).tolist() for name, f in CU_FIELDS.items()},
        }
        vendor = {
            "VS.SinrAvgDb": np.round(r.sinr_db, 1).tolist(),
            "VS.ThpVolDl": np.round(r.thp_vol_dl_kbit, 1).tolist(),
            "VS.ThpTimeDl": np.round(r.thp_time_dl_ms, 1).tolist(),
            "VS.ThpVolUl": np.round(r.thp_vol_ul_kbit, 1).tolist(),
            "VS.ThpTimeUl": np.round(r.thp_time_ul_ms, 1).tolist(),
            "VS.RACH.PreambleACellCnt": r.rach_a_cnt.tolist(),
            "VS.RACH.PreambleBCellCnt": r.rach_b_cnt.tolist(),
            "VS.RACH.PreambleDedCellCnt": r.cu.ho_in_cfra.tolist(),
        }
        return {"du": du, "cu": cu, "vendor": vendor}
