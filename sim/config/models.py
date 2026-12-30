"""Pydantic v2 models for the scenario config (config/scenario-1.v2.json).

All sections are strict (unknown keys are errors, so typos fail fast), except the 5G Core
counters (phase_v2_core), which are carried but not interpreted.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sim.timeutil import load_zone, local_to_utc_strict

MANAGED_OBJECT_CLASSES = ("NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE")
# Measured per neighbour relation; carried inside the parent NRCellCU record (ASSUMPTIONS.md C31)
RELATION_CLASS = "NRCellRelation"
SUPPORTED_SCHEMA_VERSIONS = ("2.3",)
FAULT_TYPES = (
    "cell_outage",
    "sleeping_cell",
    "interference_spike",
    "transport_bottleneck",
    "gradual_degradation",
)
RANDOM_FAULT_ID_PREFIX = "fr-"  # reserved for generated (random) fault ids
# MCS tables of TS 38.214 5.1.3.1 by the highest modulation of the SE model (carriers.*.max_mod_dl):
# (table id, number of MCS indices).
MCS_TABLES = {
    "64QAM": ("TS 38.214 Table 5.1.3.1-1", 29),
    "256QAM": ("TS 38.214 Table 5.1.3.1-2", 28),
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


# --- run / engine -----------------------------------------------------------------------------


class RunConfig(Strict):
    start_time: datetime = Field(description="Local wall-clock time in `timezone` (naive)")
    timezone: str
    duration_days: int = Field(gt=0)
    rop_seconds: int = Field(gt=0)
    time_mode: Literal["accelerated", "realtime", "backfill"]
    speed_factor: float = Field(gt=0)
    seed: int = Field(ge=0)

    @field_validator("start_time")
    @classmethod
    def _naive(cls, v: datetime) -> datetime:
        if v.tzinfo is not None:
            raise ValueError("start_time must be naive local time; the zone comes from `timezone`")
        return v

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, v: str) -> str:
        load_zone(v)  # raises ValueError for unknown zones
        return v


class NoiseConfig(Strict):
    type: Literal["lognormal"]
    sigma: float = Field(ge=0, lt=1)


class SpecialSlotSymbols(Strict):
    dl: int = Field(ge=0)
    gp: int = Field(ge=0)
    ul: int = Field(ge=0)

    @model_validator(mode="after")
    def _fourteen(self) -> SpecialSlotSymbols:
        if self.dl + self.gp + self.ul != 14:
            raise ValueError("special slot symbols dl+gp+ul must equal 14")
        return self


class ModelConfig(Strict):
    """Statistical engine constants. Every field is documented in sim/engine/ASSUMPTIONS.md."""

    ar1_phi: float = Field(0.95, ge=0, lt=1)
    rrc_conn_night_boost: float = Field(0.8, ge=0)
    rrc_conn_noise_sigma: float = Field(0.05, ge=0, lt=1)
    conn_max_z: float = Field(2.0, ge=0)
    rrc_session_s: float = Field(120, gt=0)
    rrc_fail_base: float = Field(0.003, ge=0, lt=1)
    rrc_fail_low_sinr_extra: float = Field(0.05, ge=0, lt=1)
    rrc_fail_sinr_ref_db: float = 0.0
    rrc_fail_sinr_slope_db: float = Field(2.0, gt=0)
    rrc_congestion_start_util: float = Field(0.85, gt=0, lt=1)
    rrc_congestion_fail_max: float = Field(0.05, ge=0, lt=1)
    inr_full_load: float = Field(4.0, ge=0)
    cqi1_sinr_db: float = -6.7
    cqi_step_db: float = Field(1.9, gt=0)
    cqi_reports_per_ue_min: float = Field(600, gt=0)
    ul_sinr_offset_db: float = Field(3.0, ge=0)
    rank_sinr_offset_db: float = 3.0
    rank_db_per_layer: float = Field(6.0, gt=0)
    special_slot_symbols: SpecialSlotSymbols = SpecialSlotSymbols(dl=10, gp=2, ul=2)
    overhead_dl: float = Field(0.14, ge=0, lt=1)
    overhead_ul: float = Field(0.08, ge=0, lt=1)
    max_ue_per_slot: int = Field(4, gt=0)
    bler_target: float = Field(0.10, gt=0, lt=1)
    bler_low_sinr_extra: float = Field(0.20, ge=0, lt=1)
    bler_sinr_ref_db: float = 5.0
    bler_sinr_slope_db: float = Field(2.0, gt=0)
    harq_residual_exponent: float = Field(3, gt=0)
    # Phase 3 counters (ASSUMPTIONS.md C13-C20)
    ul_active_ue_ratio: float = Field(0.6, gt=0, le=1)
    active_session_s: float = Field(20, gt=0)  # mean active (data) session length, L7
    active_max_z: float = Field(2.0, ge=0)
    prb_second_sd: float = Field(0.08, ge=0, lt=1)
    queue_rho_max: float = Field(0.95, gt=0, lt=1)
    rlc_delay_base_ms: float = Field(2.0, gt=0)
    air_if_delay_slots: float = Field(2.0, gt=0)
    harq_rtt_slots: float = Field(8.0, ge=0)
    rach_preambles_per_attempt: float = Field(1.1, ge=1)
    rach_group_b_share: float = Field(0.1, ge=0, le=1)
    # Phase 3 CU counters and mobility (ASSUMPTIONS.md C24-C30)
    uecntx_per_rrc_setup: float = Field(0.9, gt=0, le=1)
    uecntx_fail: float = Field(0.002, ge=0, lt=1)
    drbs_per_context: float = Field(1.2, ge=1, le=2)
    drb_fail_base: float = Field(0.002, ge=0, lt=1)
    drb_drop_per_session_s: float = Field(1e-4, ge=0)
    drb_drop_low_sinr_extra_per_s: float = Field(1e-3, ge=0)
    rlf_per_conn_hour: float = Field(0.02, ge=0)
    rlf_low_sinr_extra_per_conn_hour: float = Field(0.5, ge=0)
    reestab_success: float = Field(0.9, ge=0, le=1)
    reestab_with_context_share: float = Field(0.85, ge=0, le=1)
    reestab_outage_share: float = Field(0.6, ge=0, le=1)
    ho_rate_per_conn_hour: dict[Literal["low", "medium", "high"], float] = Field(
        default_factory=lambda: {"low": 0.5, "medium": 2.0, "high": 6.0}
    )
    ho_inter_gnb_share: float = Field(0.1, ge=0, le=1)
    ho_fail_base: float = Field(0.005, ge=0, lt=1)
    ho_fail_load_start_util: float = Field(0.8, gt=0, lt=1)
    ho_fail_load_max: float = Field(0.1, ge=0, lt=1)
    ho_fail_low_sinr_extra: float = Field(0.1, ge=0, lt=1)
    ho_cfra_share: float = Field(0.8, ge=0, le=1)
    # Active UEs from served load (engine.active_ues = "littles_law", ASSUMPTIONS.md L8)
    ue_stretch_rho_max: float = Field(0.95, gt=0, lt=1)  # load cap; above it sessions abandon
    ue_stretch_max: float = Field(1.5, ge=1)  # cap on the time-in-system factor
    # reference load: the traffic model's active UEs hold up to it; only load above it stretches
    ue_stretch_rho_ref: float = Field(0.7, ge=0, lt=1)
    pdcp_delay_base_ms: float = Field(1.0, gt=0)
    pdcp_sdu_kbit: float = Field(11.2, gt=0)
    gnb_baseband_w: float = Field(800.0, ge=0)

    @model_validator(mode="after")
    def _ranges(self) -> ModelConfig:
        if self.rrc_fail_base + self.rrc_fail_low_sinr_extra >= 1:
            raise ValueError("rrc_fail_base + rrc_fail_low_sinr_extra must be < 1")
        if self.bler_target + self.bler_low_sinr_extra >= 1:
            raise ValueError("bler_target + bler_low_sinr_extra must be < 1")
        if (
            set(self.ho_rate_per_conn_hour) != {"low", "medium", "high"}
            or min(self.ho_rate_per_conn_hour.values()) < 0
        ):
            raise ValueError("ho_rate_per_conn_hour needs low, medium, high >= 0")
        if self.ho_fail_base + self.ho_fail_load_max + self.ho_fail_low_sinr_extra >= 1:
            raise ValueError("ho_fail_base + ho_fail_load_max + ho_fail_low_sinr_extra must be < 1")
        return self


class CellVariationConfig(Strict):
    """Fixed per-cell offsets, drawn once per cell from the seed (ASSUMPTIONS.md L6)."""

    load_sigma: float = Field(0.25, ge=0, lt=1)
    sinr_offset_sd_db: float = Field(3.0, ge=0)


class RelationVariationConfig(Strict):
    """Fixed per-relation handover failure rates, drawn once per relation (ASSUMPTIONS.md C32).

    Off: every relation uses model.ho_fail_base (the v0.2.0 model, bit-identical output)."""

    enabled: bool = False
    fail_sigma: float = Field(0.5, ge=0, lt=2)  # lognormal (mean 1) multiplier on ho_fail_base
    problem_share: float = Field(0.01, ge=0, le=1)  # relations with a persistent problem
    problem_fail_min: float = Field(0.3, ge=0, lt=1)
    problem_fail_max: float = Field(0.6, ge=0, lt=1)

    @model_validator(mode="after")
    def _range(self) -> RelationVariationConfig:
        if self.problem_fail_min > self.problem_fail_max:
            raise ValueError("problem_fail_min must be <= problem_fail_max")
        return self


class EngineConfig(Strict):
    type: Literal["statistical"]
    noise: NoiseConfig
    interference_coupling: float = Field(ge=0, le=1)
    consistency_checks: bool = True
    cell_variation: CellVariationConfig = CellVariationConfig()
    relation_variation: RelationVariationConfig = RelationVariationConfig()
    # "traffic": active UEs = the traffic model's mean (v0.2.0). "littles_law": arrivals from
    # the traffic model, time in system stretched by the cell load (ASSUMPTIONS.md L8)
    active_ues: Literal["traffic", "littles_law"] = "traffic"
    model: ModelConfig = ModelConfig()


# --- radio / personas / topology --------------------------------------------------------------


class PowerModel(Strict):
    """Radio unit input power (W) of one cell: idle + (max - idle) x DL PRB use; sleep when the
    cell is out of service (ASSUMPTIONS.md P1)."""

    idle: float = Field(ge=0)
    max: float = Field(gt=0)
    sleep: float = Field(ge=0)

    @model_validator(mode="after")
    def _order(self) -> PowerModel:
        if not self.sleep <= self.idle <= self.max:
            raise ValueError("power_model_w needs sleep <= idle <= max")
        return self


class Carrier(Strict):
    band: str
    duplex: Literal["TDD", "FDD"]
    bandwidth_mhz: float = Field(gt=0)
    scs_khz: Literal[15, 30, 60, 120]
    max_prb: int = Field(gt=0)
    tdd_pattern: str | None = None
    max_layers_dl: int = Field(ge=1, le=8)
    max_layers_ul: int = Field(ge=1, le=4)
    max_mod_dl: Literal["64QAM", "256QAM"]
    idle_prb_floor: float = Field(
        0.05, ge=0, lt=1, description="PRB share used by common channels with no traffic"
    )
    power_model_w: PowerModel

    @model_validator(mode="after")
    def _tdd(self) -> Carrier:
        if self.duplex == "TDD":
            if not self.tdd_pattern or not re.fullmatch(r"[DSU]+", self.tdd_pattern):
                raise ValueError("TDD carriers need tdd_pattern made of D, S and U (e.g. DDDSU)")
        elif self.tdd_pattern is not None:
            raise ValueError("tdd_pattern is only valid for TDD carriers")
        return self


class SinrDb(Strict):
    mean: float
    std: float = Field(gt=0)


class Persona(Strict):
    diurnal_profile: list[float] = Field(min_length=24, max_length=24)
    weekend_factor: float = Field(gt=0)
    peak_active_ues: float = Field(gt=0)
    dl_mbps_per_active_ue: float = Field(gt=0)
    ul_dl_ratio: float = Field(ge=0)
    service_mix: dict[str, float]
    mobility: Literal["low", "medium", "high"]
    sinr_db: SinrDb
    rrc_conn_per_active_ue: float = Field(
        ge=1, description="RRC-connected UEs per active UE at the busy hour (ASSUMPTIONS.md C3)"
    )

    @field_validator("diurnal_profile")
    @classmethod
    def _profile(cls, v: list[float]) -> list[float]:
        if any(x < 0 for x in v) or max(v) <= 0:
            raise ValueError("diurnal_profile values must be >= 0 with at least one > 0")
        return v

    @field_validator("service_mix")
    @classmethod
    def _mix(cls, v: dict[str, float]) -> dict[str, float]:
        if any(x < 0 for x in v.values()) or abs(sum(v.values()) - 1) > 1e-6:
            raise ValueError("service_mix shares must be >= 0 and sum to 1")
        return v


class CellGroup(Strict):
    group_id: str
    count: int = Field(gt=0)
    persona: str
    carrier: str
    load_scale: float = Field(1.0, gt=0)


class Gnb(Strict):
    gnb_id: int = Field(gt=0)
    name: str
    cell_groups: list[CellGroup] = Field(min_length=1)


class CellNaming(Strict):
    cell_id_format: str
    pci_assignment: Literal["auto"]


class Neighbours(Strict):
    mode: Literal["auto"]
    same_group_max: int = Field(ge=0)
    cross_group_max: int = Field(ge=0)
    cross_gnb: bool

    @field_validator("cross_gnb")
    @classmethod
    def _no_cross_gnb(cls, v: bool) -> bool:
        if v:
            raise ValueError("cross_gnb neighbours are not supported in v1")
        return v


class Calendar(Strict):
    holidays: list[date] = []
    holiday_treated_as: Literal["weekend"]


# --- PM ---------------------------------------------------------------------------------------


AggregationRule = Literal[
    "sum", "avg", "max", "min", "last", "bin_sum", "ratio_of_sums", "weighted_avg"
]


class RatioSpec(Strict):
    """Rollup of a ratio counter: scale * sum(num) / sum(den) (never an average of ratios)."""

    num: str
    den: str
    scale: float = 1.0


class _Aggregated(Strict):
    """How a measurement is rolled up from 1-minute to 15-minute / 1-hour (clickhouse 006).

    weighted_avg: sum(value * weight) / sum(weight) over the period, NULL when sum(weight) = 0;
    `weight` names a scalar counter or vendor extension of the same managed object (its per-ROP
    values are the weights, whatever its own rollup rule).
    """

    aggregation: AggregationRule | None = None
    ratio: RatioSpec | None = None
    weight: str | None = None

    @model_validator(mode="after")
    def _rule_parameters(self) -> _Aggregated:
        if (self.aggregation == "ratio_of_sums") != (self.ratio is not None):
            raise ValueError("'ratio' is required exactly when aggregation is 'ratio_of_sums'")
        if (self.aggregation == "weighted_avg") != (self.weight is not None):
            raise ValueError("'weight' is required exactly when aggregation is 'weighted_avg'")
        return self


class Measurement(_Aggregated):
    name: str
    clause: str
    unit: str
    subcounters: list[str] | None = None
    bins: str | None = None
    bin_count: int | None = Field(None, gt=0)
    mcs_table: str | None = None
    note: str = ""
    verify_name: bool = False

    @model_validator(mode="after")
    def _bins(self) -> Measurement:
        if (self.aggregation == "bin_sum") != (self.bin_count is not None):
            raise ValueError(f"{self.name}: 'bin_count' is required exactly for bin_sum rules")
        if self.mcs_table is not None and self.mcs_table not in {t for t, _ in MCS_TABLES.values()}:
            raise ValueError(f"{self.name}: unknown mcs_table {self.mcs_table!r}")
        return self


class DnFormat(Strict):
    NRCellDU: str
    NRCellCU: str
    GNBCUUPFunction: str
    PEE: str
    # child of NRCellCU (TS 28.541); {target_index} = the adjacent cell's index (same gNB)
    NRCellRelation: str | None = None


class VendorExt(_Aggregated):
    name: str
    object: Literal["NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE"]
    unit: str
    note: str = ""

    @field_validator("name")
    @classmethod
    def _vs_prefix(cls, v: str) -> str:
        if not v.startswith("VS."):
            raise ValueError("vendor extension names must start with 'VS.'")
        return v


class PhaseV2Core(Loose):
    enabled: bool

    @field_validator("enabled")
    @classmethod
    def _disabled(cls, v: bool) -> bool:
        if v:
            raise ValueError("5G Core counters (phase_v2_core) are not implemented; keep disabled")
        return v


class KpiFactor(Strict):
    """sum(num) / sum(den), or sum(num) / number of ROPs in the period when per_rop is set."""

    num: list[str] = Field(min_length=1)
    den: list[str] | None = Field(None, min_length=1)
    per_rop: bool = False

    @model_validator(mode="after")
    def _one_denominator(self) -> KpiFactor:
        if (self.den is None) != self.per_rop:
            raise ValueError("a KPI factor needs exactly one of 'den' and 'per_rop: true'")
        return self


class KpiTerm(Strict):
    """Weighted mean over the period: sum((v1 + v2 + ...) * weight) / sum(weight).

    The values are mean-valued counters (e.g. delays) of one managed object class and the weight
    is a scalar counter of the same class (e.g. the TBs or SDUs the mean is taken over). Minutes
    with weight 0 (an outage, no traffic) drop out; NULL when the weight sums to 0.
    """

    values: list[str] = Field(min_length=1)
    weight: str


class KpiBinShare(Strict):
    """sum of the samples in the bins >= num_min_pct / sum of the samples in the bins >=
    den_min_pct, of a bin_sum distribution over 0..100 % (e.g. RRU.PrbTotDlDist). Both
    thresholds must be bin edges. NULL when no sample is >= den_min_pct."""

    dist: str
    num_min_pct: float = Field(ge=0, lt=100)
    den_min_pct: float = Field(ge=0, lt=100)

    @model_validator(mode="after")
    def _den_below_num(self) -> KpiBinShare:
        if self.den_min_pct > self.num_min_pct:
            raise ValueError("bin_share: den_min_pct must be <= num_min_pct")
        return self


CELL_CLASSES = ("NRCellDU", "NRCellCU")


class DerivedKpi(Strict):
    """A KPI computed in ClickHouse, in one of three forms (None of them: pending):

    - factors: scale * product over factors of sum(num) / sum(den)
    - terms: scale * sum over terms of a weighted mean (KpiTerm), e.g. a sum of mean delays
    - bin_share: scale * share of distribution samples above a threshold (KpiBinShare)

    Sums run over all minutes of the rollup period, so rates are ratios of sums, never averages
    of per-minute ratios. level "cell": one value per cell (counters of NRCellDU / NRCellCU
    only); level "gnb": one value per gNB, sums over all managed objects of the gNB; level
    "relation": one value per NRCellRelation, from its own measurements (pm.phase_v1_ran.
    NRCellRelation; factors only). complement: scale * (1 - the factors' product), e.g. the
    share of established DRBs not released abnormally (factors only).
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    kpi: str
    clause: str
    formula: str
    unit: str = ""
    scale: float = 1.0
    level: Literal["cell", "gnb", "relation"] = "cell"
    complement: bool = False
    factors: list[KpiFactor] | None = None
    terms: list[KpiTerm] | None = Field(None, min_length=1)
    bin_share: KpiBinShare | None = None
    note: str = ""

    @model_validator(mode="after")
    def _one_form(self) -> DerivedKpi:
        if sum(x is not None for x in (self.factors, self.terms, self.bin_share)) > 1:
            raise ValueError(f"{self.id}: give at most one of factors, terms, bin_share")
        if (self.complement or self.level == "relation") and self.factors is None:
            raise ValueError(f"{self.id}: complement and level 'relation' need factors")
        return self

    @property
    def defined(self) -> bool:
        return any(x is not None for x in (self.factors, self.terms, self.bin_share))

    def counter_names(self) -> list[str]:
        """Every counter the formula reads."""
        names: list[str] = []
        for f in self.factors or []:
            names += f.num + (f.den or [])
        for t in self.terms or []:
            names += [*t.values, t.weight]
        if self.bin_share is not None:
            names.append(self.bin_share.dist)
        return names


class PmConfig(Strict):
    spec: dict[str, str]
    granularity_sec: int = Field(gt=0)
    rollups_sec: list[int]
    dn_format: DnFormat
    phase_v1_ran: dict[
        Literal["NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE", "NRCellRelation"],
        list[Measurement],
    ]
    derived_kpis_clickhouse: list[DerivedKpi] = []
    vendor_ext: list[VendorExt] = []
    phase_v2_core: PhaseV2Core

    def measurement(self, obj_class: str, name: str) -> Measurement:
        for m in self.phase_v1_ran.get(obj_class, []):  # type: ignore[call-overload]
            if m.name == name:
                return m
        raise KeyError(f"{name} is not listed in pm.phase_v1_ran.{obj_class}")

    @property
    def record_classes(self) -> dict[str, list[Measurement]]:
        """phase_v1_ran without NRCellRelation: the classes with their own PM records (and
        pm_1m rows). Relation measurements travel inside their NRCellCU record."""
        return {c: ms for c, ms in self.phase_v1_ran.items() if c != RELATION_CLASS}

    @property
    def relation_measurements(self) -> list[Measurement]:
        return self.phase_v1_ran.get(RELATION_CLASS, [])  # type: ignore[call-overload]

    def locate(self, name: str) -> tuple[str, str, _Aggregated]:
        """(object class, pm_1m map column, entry) of a measurement or vendor extension.
        NRCellRelation entries are not searched: their names are NRCellCU names too."""
        for v in self.vendor_ext:
            if v.name == name:
                return v.object, "vendor_ext", v
        for cls_name, ms in self.record_classes.items():
            for m in ms:
                if m.name == name:
                    column = "dists" if m.aggregation == "bin_sum" else "counters"
                    return cls_name, column, m
        raise KeyError(f"{name} is not in pm.phase_v1_ran or pm.vendor_ext")

    @model_validator(mode="after")
    def _kpis_and_ratios_reference_known_counters(self) -> PmConfig:
        errors: list[str] = []
        ids = [k.id for k in self.derived_kpis_clickhouse]
        if len(set(ids)) != len(ids):
            errors.append("duplicate derived_kpis_clickhouse[].id")
        names = [kpi.counter_names() for kpi in self.derived_kpis_clickhouse]
        entries: list[_Aggregated] = [*self.vendor_ext]
        entries += [m for ms in self.phase_v1_ran.values() for m in ms]
        names += [[e.ratio.num, e.ratio.den] for e in entries if e.ratio]
        names += [[e.weight] for e in entries if e.weight]
        for name in {n for group in names for n in group}:
            try:
                self.locate(name)
            except KeyError as err:
                errors.append(str(err).strip("'\""))
        if errors:
            raise ValueError("; ".join(sorted(errors)))
        for cls_name, ms in self.phase_v1_ran.items():
            for m in ms:
                if m.aggregation is None:
                    errors.append(f"{cls_name}.{m.name} has no 'aggregation' rule")
        for e, cls_name in [(v, v.object) for v in self.vendor_ext] + [
            (m, c) for c, ms in self.phase_v1_ran.items() for m in ms
        ]:
            if e.weight is None:
                continue
            w_cls, _, w = self.locate(e.weight)
            if w_cls != cls_name or w.aggregation in ("bin_sum", "ratio_of_sums", "weighted_avg"):
                errors.append(
                    f"weight {e.weight} of {e.name} must be a scalar counter of {cls_name}"
                )
        relation = {m.name for m in self.relation_measurements}
        for kpi in self.derived_kpis_clickhouse:
            errors += self._kpi_form_errors(kpi)
            if kpi.level == "relation":
                for n in kpi.counter_names():
                    if n not in relation:
                        errors.append(
                            f"relation-level KPI {kpi.id} uses {n} (not an NRCellRelation counter)"
                        )
                for f in kpi.factors or []:
                    if f.per_rop:
                        errors.append(f"relation-level KPI {kpi.id}: per_rop is not supported")
                continue
            if kpi.level != "cell":
                continue
            for n in kpi.counter_names():
                if self.locate(n)[0] not in CELL_CLASSES:
                    errors.append(f"cell-level KPI {kpi.id} uses {n} (not a cell counter)")
        if errors:
            raise ValueError("; ".join(sorted(errors)))
        return self

    def _kpi_form_errors(self, kpi: DerivedKpi) -> list[str]:
        errors: list[str] = []
        scalar = ("sum", "avg", "max", "min", "last")
        for t in kpi.terms or []:
            w_cls, _, w = self.locate(t.weight)
            if w.aggregation not in scalar:
                errors.append(f"KPI {kpi.id}: weight {t.weight} must be a scalar counter")
            for v in t.values:
                v_cls, _, e = self.locate(v)
                if v_cls != w_cls or e.aggregation in ("bin_sum", "ratio_of_sums"):
                    errors.append(f"KPI {kpi.id}: {v} must be a mean of {w_cls} (as {t.weight})")
        if (b := kpi.bin_share) is not None:
            _, _, d = self.locate(b.dist)
            if d.aggregation != "bin_sum" or not isinstance(d, Measurement):
                errors.append(f"KPI {kpi.id}: {b.dist} is not a distribution (bin_sum)")
            else:
                width = 100.0 / (d.bin_count or 1)
                for th in (b.num_min_pct, b.den_min_pct):
                    if abs(th / width - round(th / width)) > 1e-9:
                        errors.append(f"KPI {kpi.id}: {th} % is not a bin edge of {b.dist}")
        return errors


# --- faults and scenario events ---------------------------------------------------------------


def _ordered_pair(v: tuple[float, float], lo_min: float, hi_max: float | None = None):
    lo, hi = v
    if not (lo_min <= lo <= hi) or (hi_max is not None and hi > hi_max):
        bound = f"[{lo_min}, {hi_max}]" if hi_max is not None else f">= {lo_min}"
        raise ValueError(f"range {list(v)} must be ordered (lo <= hi) and within {bound}")
    return v


class _RandomFault(Strict):
    duration_min: tuple[int, int]

    @field_validator("duration_min")
    @classmethod
    def _duration(cls, v: tuple[int, int]) -> tuple[int, int]:
        return _ordered_pair(v, 1)


class CellRandomFault(_RandomFault):
    rate_per_cell_per_day: float = Field(ge=0)


class InterferenceRandom(CellRandomFault):
    sinr_drop_db: tuple[float, float]

    @field_validator("sinr_drop_db")
    @classmethod
    def _drop(cls, v: tuple[float, float]) -> tuple[float, float]:
        return _ordered_pair(v, 0.0)


class DegradationRandom(CellRandomFault):
    sinr_drift_db_per_day: float = Field(gt=0)
    sinr_drift_max_db: float = Field(9.0, gt=0, description="SINR loss never exceeds this (dB)")


class TransportRandom(_RandomFault):
    rate_per_gnb_per_day: float = Field(ge=0)
    capacity_cap_pct: tuple[float, float]

    @field_validator("capacity_cap_pct")
    @classmethod
    def _cap(cls, v: tuple[float, float]) -> tuple[float, float]:
        if v[0] <= 0:
            raise ValueError("capacity_cap_pct must be > 0")
        return _ordered_pair(v, 0.0, 100.0)


class RandomFaults(Strict):
    cell_outage: CellRandomFault
    sleeping_cell: CellRandomFault
    interference_spike: InterferenceRandom
    transport_bottleneck: TransportRandom
    gradual_degradation: DegradationRandom


class _ScheduledFault(Strict):
    fault_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    start: datetime = Field(
        description="Naive = local wall-clock time in run.timezone; an explicit offset is honoured"
    )
    duration_min: int = Field(gt=0)

    @field_validator("fault_id")
    @classmethod
    def _not_random_prefix(cls, v: str) -> str:
        if v.startswith(RANDOM_FAULT_ID_PREFIX):
            raise ValueError(f"fault ids starting with {RANDOM_FAULT_ID_PREFIX!r} are reserved")
        return v

    def start_utc(self, zone_name: str) -> datetime:
        return local_to_utc_strict(self.start, zone_name)


class ScheduledCellOutage(_ScheduledFault):
    type: Literal["cell_outage"]
    cell_id: str


class ScheduledSleepingCell(_ScheduledFault):
    type: Literal["sleeping_cell"]
    cell_id: str


class ScheduledInterference(_ScheduledFault):
    type: Literal["interference_spike"]
    cell_id: str
    sinr_drop_db: float = Field(gt=0)


class ScheduledDegradation(_ScheduledFault):
    type: Literal["gradual_degradation"]
    cell_id: str
    sinr_drift_db_per_day: float | None = Field(
        None, gt=0, description="Default: faults.random.gradual_degradation.sinr_drift_db_per_day"
    )


class ScheduledTransport(_ScheduledFault):
    type: Literal["transport_bottleneck"]
    gnb_id: int
    capacity_cap_pct: float = Field(gt=0, le=100)


ScheduledFault = Annotated[
    ScheduledCellOutage
    | ScheduledSleepingCell
    | ScheduledInterference
    | ScheduledDegradation
    | ScheduledTransport,
    Field(discriminator="type"),
]


class FaultsConfig(Strict):
    enabled: bool
    publish_labels: bool
    random: RandomFaults
    scheduled: list[ScheduledFault] = []


Weekday = Literal["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
WEEKDAYS: tuple[str, ...] = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def _hhmm_minutes(v: str) -> int:
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", v)
    if not m:
        raise ValueError(f"time {v!r} must be HH:MM (00:00..23:59)")
    return int(m.group(1)) * 60 + int(m.group(2))


class Recurrence(Strict):
    """Weekly, local wall-clock time in run.timezone; start < end on the same day."""

    weekday: Weekday
    start: str
    end: str

    @property
    def start_minute(self) -> int:
        return _hhmm_minutes(self.start)

    @property
    def end_minute(self) -> int:
        return _hhmm_minutes(self.end)

    @model_validator(mode="after")
    def _order(self) -> Recurrence:
        if self.end_minute <= self.start_minute:
            raise ValueError("recurrence end must be after start on the same day")
        return self


class EventTarget(Strict):
    group_id: str


class CrowdEvent(Strict):
    """Offered load and active UEs of the target group x multiplier, ramped at both ends."""

    event_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    type: Literal["crowd"]
    kind: str = Field(
        "crowd", pattern=r"^[a-z][a-z0-9_]*$", description="Label kind on ran.event.v1"
    )
    description: str = ""
    target: EventTarget
    recurrence: Recurrence
    load_multiplier: float = Field(gt=0)
    ramp_minutes: int = Field(ge=0)

    @model_validator(mode="after")
    def _ramps_fit(self) -> CrowdEvent:
        if 2 * self.ramp_minutes > self.recurrence.end_minute - self.recurrence.start_minute:
            raise ValueError(f"{self.event_id}: 2 x ramp_minutes exceeds the event duration")
        return self


class SpilloverEvent(Strict):
    """Neighbours of a cell in outage absorb this share of its offered load."""

    event_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    type: Literal["spillover"]
    description: str = ""
    absorb_share: float = Field(ge=0, le=1)


ScenarioEvent = Annotated[CrowdEvent | SpilloverEvent, Field(discriminator="type")]


# --- control actions (rapp.action.v1) --------------------------------------------------------


class ActionsConfig(Strict):
    """Control requests from rApps (cell_sleep / cell_wake), applied by a paced run
    (sim/actions; ASSUMPTIONS.md A1-A8). Defaults apply when the section is absent."""

    enabled: bool = True
    # share of an energy-saving cell's offered load its same-carrier neighbours are asked to take
    # (each up to its headroom, as for an outage); the rest is lost
    es_absorb_share: float = Field(1.0, ge=0, le=1)
    # a request whose data_time is more than this many ROPs before the effective ROP: too_late
    max_age_rops: int = Field(15, ge=1)
    # a cell's sleep state changes at most once per this many ROPs: rate_limited
    min_dwell_rops: int = Field(15, ge=1)
    # cell_wake reasons that mark an overload wake (a neighbour is overloaded): never
    # rate_limited, so the rApp can always relieve an overloaded neighbour at once
    overload_wake_reasons: list[str] = Field(default_factory=lambda: ["neighbour_load_high"])
    # fault types that raise an alarm the operator (and an rApp) would see: only these reject a
    # cell_sleep as in_fault. A fault type without an alarm (sleeping_cell, interference_spike,
    # gradual_degradation) is never revealed by a control_result.
    alarmed_fault_types: list[str] = Field(
        default_factory=lambda: ["cell_outage", "transport_bottleneck"]
    )

    @field_validator("alarmed_fault_types")
    @classmethod
    def _known_fault_types(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - set(FAULT_TYPES))
        if unknown:
            raise ValueError(f"unknown fault types {unknown}; known: {list(FAULT_TYPES)}")
        return v


# --- root -------------------------------------------------------------------------------------


class KafkaOutput(Strict):
    bootstrap_servers: str
    topics: dict[str, str]
    key: Literal["meas_obj_ldn"]

    @field_validator("topics")
    @classmethod
    def _needed_topics(cls, v: dict[str, str]) -> dict[str, str]:
        missing = {"pm", "topology", "run", "event"} - set(v)
        if missing:
            raise ValueError(f"output.kafka.topics needs {sorted(missing)}")
        return v


class RedisOutput(Strict):
    url: str
    latest_kpi_key: str = Field(pattern=r"\{meas_obj_ldn\}")
    control_channel: str
    status_key: str = "sim:status"
    latest_ttl_rops: int = Field(2, ge=1)


class OutputConfig(Strict):
    encoding: Literal["json"]
    kafka: KafkaOutput
    redis: RedisOutput


class Scenario(Strict):
    schema_version: str
    scenario_id: str
    description: str = ""
    run: RunConfig
    engine: EngineConfig
    output: OutputConfig
    carriers: dict[str, Carrier] = Field(min_length=1)
    personas: dict[str, Persona] = Field(min_length=1)
    gnbs: list[Gnb] = Field(min_length=1)
    cell_naming: CellNaming
    neighbours: Neighbours
    calendar: Calendar
    events: list[ScenarioEvent] = []
    faults: FaultsConfig
    pm: PmConfig
    actions: ActionsConfig = ActionsConfig()

    @model_validator(mode="after")
    def _cross_refs(self) -> Scenario:
        errors: list[str] = []
        if self.schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            errors.append(
                f"schema_version {self.schema_version!r} is not supported "
                f"(expected one of {SUPPORTED_SCHEMA_VERSIONS})"
            )
        gnb_ids = [g.gnb_id for g in self.gnbs]
        if len(set(gnb_ids)) != len(gnb_ids):
            errors.append(f"duplicate gnb_id in gnbs: {gnb_ids}")
        group_ids = [cg.group_id for g in self.gnbs for cg in g.cell_groups]
        if len(set(group_ids)) != len(group_ids):
            errors.append("duplicate cell_groups[].group_id")
        for g in self.gnbs:
            for cg in g.cell_groups:
                if cg.persona not in self.personas:
                    errors.append(f"{cg.group_id}: unknown persona '{cg.persona}'")
                if cg.carrier not in self.carriers:
                    errors.append(f"{cg.group_id}: unknown carrier '{cg.carrier}'")
        if self.run.rop_seconds != self.pm.granularity_sec:
            errors.append("run.rop_seconds must equal pm.granularity_sec")
        for cls_name in MANAGED_OBJECT_CLASSES:
            fmt = getattr(self.pm.dn_format, cls_name)
            if "{gnb_id}" not in fmt:
                errors.append(f"pm.dn_format.{cls_name} must contain {{gnb_id}}")
            if cls_name.startswith("NRCell") and "{index}" not in fmt:
                errors.append(f"pm.dn_format.{cls_name} must contain {{index}}")
        if "{gnb_id" not in self.cell_naming.cell_id_format or "{index" not in (
            self.cell_naming.cell_id_format
        ):
            errors.append("cell_naming.cell_id_format must use {gnb_id} and {index}")
        errors += self._check_relations()
        if not errors:
            errors += self._check_pm_tables() + self._check_events() + self._check_faults()
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def cell_gnb(self) -> dict[str, int]:
        """cell_id -> gnb_id. Indices are 1-based and contiguous across a gNB's groups
        (the same rule as sim.topology.build)."""
        out: dict[str, int] = {}
        for g in self.gnbs:
            n = sum(cg.count for cg in g.cell_groups)
            for index in range(1, n + 1):
                out[self.cell_naming.cell_id_format.format(gnb_id=g.gnb_id, index=index)] = g.gnb_id
        return out

    @property
    def spillover_share(self) -> float:
        return next((e.absorb_share for e in self.events if isinstance(e, SpilloverEvent)), 0.0)

    def _check_relations(self) -> list[str]:
        """NRCellRelation measurements need a DN format, and each must also be an NRCellCU
        measurement: a relation counter is the per-relation split of the cell's counter."""
        rel = self.pm.relation_measurements
        fmt = self.pm.dn_format.NRCellRelation
        if not rel:
            return []
        errors = []
        if fmt is None:
            errors.append("pm.phase_v1_ran.NRCellRelation needs pm.dn_format.NRCellRelation")
        elif not all(k in fmt for k in ("{gnb_id}", "{index}", "{target_index}")):
            errors.append(
                "pm.dn_format.NRCellRelation must contain {gnb_id}, {index}, {target_index}"
            )
        cu = {m.name: m for m in self.pm.phase_v1_ran.get("NRCellCU", [])}
        for m in rel:
            if m.name not in cu:
                errors.append(f"NRCellRelation.{m.name} is not an NRCellCU measurement")
            elif (cu[m.name].clause, cu[m.name].unit) != (m.clause, m.unit):
                errors.append(f"NRCellRelation.{m.name}: clause and unit must match NRCellCU")
        return errors

    def _check_pm_tables(self) -> list[str]:
        errors = []
        for cls_name, ms in self.pm.phase_v1_ran.items():
            for m in ms:
                if m.mcs_table is None:
                    continue
                for c_name, c in self.carriers.items():
                    table, n = MCS_TABLES[c.max_mod_dl]
                    if (m.mcs_table, m.bin_count) != (table, n):
                        errors.append(
                            f"{cls_name}.{m.name}: carrier {c_name} ({c.max_mod_dl}) uses {table} "
                            f"with {n} bins, config says {m.mcs_table} with {m.bin_count}"
                        )
        return errors

    def _check_events(self) -> list[str]:
        errors = []
        ids = [e.event_id for e in self.events]
        if len(set(ids)) != len(ids):
            errors.append("duplicate events[].event_id")
        groups = {cg.group_id for g in self.gnbs for cg in g.cell_groups}
        for e in self.events:
            if isinstance(e, CrowdEvent) and e.target.group_id not in groups:
                errors.append(f"event {e.event_id}: unknown group_id {e.target.group_id!r}")
        if sum(isinstance(e, SpilloverEvent) for e in self.events) > 1:
            errors.append("at most one spillover event is allowed")
        return errors

    def _check_faults(self) -> list[str]:
        errors = []
        sched = self.faults.scheduled
        ids = [f.fault_id for f in sched]
        if len(set(ids)) != len(ids):
            errors.append("duplicate faults.scheduled[].fault_id")
        cells = self.cell_gnb()
        gnbs = {g.gnb_id for g in self.gnbs}
        spans: list[tuple[str, set[str], datetime, datetime]] = []
        for f in sched:
            if isinstance(f, ScheduledTransport):
                if f.gnb_id not in gnbs:
                    errors.append(f"fault {f.fault_id}: unknown gnb_id {f.gnb_id}")
                    continue
                targets = {c for c, g in cells.items() if g == f.gnb_id}
            else:
                if f.cell_id not in cells:
                    errors.append(f"fault {f.fault_id}: unknown cell_id {f.cell_id!r}")
                    continue
                targets = {f.cell_id}
            try:
                start = f.start_utc(self.run.timezone)
            except ValueError as err:
                errors.append(f"fault {f.fault_id}: {err}")
                continue
            spans.append((f.fault_id, targets, start, start + timedelta(minutes=f.duration_min)))
        for i, (a_id, a_t, a_s, a_e) in enumerate(spans):
            for b_id, b_t, b_s, b_e in spans[i + 1 :]:
                if a_t & b_t and a_s < b_e and b_s < a_e:
                    errors.append(f"scheduled faults {a_id} and {b_id} overlap on the same cells")
        return errors
