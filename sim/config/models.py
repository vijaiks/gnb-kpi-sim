"""Pydantic v2 models for the scenario config (config/scenario-1.v2.json).

Sections used by the current phase are strict (unknown keys are errors, so typos fail fast).
Sections owned by later phases (output, events, faults, derived KPIs, 5GC) are kept loose:
they are parsed and carried, but their contents are not interpreted yet.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sim.timeutil import load_zone

MANAGED_OBJECT_CLASSES = ("NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE")
SUPPORTED_SCHEMA_VERSIONS = ("2.2",)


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

    @model_validator(mode="after")
    def _ranges(self) -> ModelConfig:
        if self.rrc_fail_base + self.rrc_fail_low_sinr_extra >= 1:
            raise ValueError("rrc_fail_base + rrc_fail_low_sinr_extra must be < 1")
        if self.bler_target + self.bler_low_sinr_extra >= 1:
            raise ValueError("bler_target + bler_low_sinr_extra must be < 1")
        return self


class CellVariationConfig(Strict):
    """Fixed per-cell offsets, drawn once per cell from the seed (ASSUMPTIONS.md L6)."""

    load_sigma: float = Field(0.25, ge=0, lt=1)
    sinr_offset_sd_db: float = Field(3.0, ge=0)


class EngineConfig(Strict):
    type: Literal["statistical"]
    noise: NoiseConfig
    interference_coupling: float = Field(ge=0, le=1)
    consistency_checks: bool = True
    cell_variation: CellVariationConfig = CellVariationConfig()
    model: ModelConfig = ModelConfig()


# --- radio / personas / topology --------------------------------------------------------------


class PowerModel(Strict):
    idle: float = Field(ge=0)
    max: float = Field(gt=0)
    sleep: float = Field(ge=0)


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


AggregationRule = Literal["sum", "avg", "max", "min", "last", "bin_sum", "ratio_of_sums"]


class RatioSpec(Strict):
    """Rollup of a ratio counter: scale * sum(num) / sum(den) (never an average of ratios)."""

    num: str
    den: str
    scale: float = 1.0


class _Aggregated(Strict):
    """How a measurement is rolled up from 1-minute to 15-minute / 1-hour (clickhouse 006).

    A measurement without a rule is not produced by the simulator yet.
    """

    aggregation: AggregationRule | None = None
    ratio: RatioSpec | None = None

    @model_validator(mode="after")
    def _ratio_iff_ratio_rule(self) -> _Aggregated:
        if (self.aggregation == "ratio_of_sums") != (self.ratio is not None):
            raise ValueError("'ratio' is required exactly when aggregation is 'ratio_of_sums'")
        return self


class Measurement(_Aggregated):
    name: str
    clause: str
    unit: str
    subcounters: list[str] | None = None
    bins: str | None = None
    verify_name: bool = False


class DnFormat(Strict):
    NRCellDU: str
    NRCellCU: str
    GNBCUUPFunction: str
    PEE: str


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
    num: list[str] = Field(min_length=1)
    den: list[str] = Field(min_length=1)


class DerivedKpi(Strict):
    """A KPI computed in ClickHouse: scale * product over factors of sum(num) / sum(den).

    Sums run over all minutes of the rollup period, so rates are ratios of sums, never averages
    of per-minute ratios. ``factors`` is None when the formula is not of that form yet.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    kpi: str
    clause: str
    formula: str
    unit: str = ""
    scale: float = 1.0
    factors: list[KpiFactor] | None = None


class PmConfig(Strict):
    spec: dict[str, str]
    granularity_sec: int = Field(gt=0)
    rollups_sec: list[int]
    dn_format: DnFormat
    phase_v1_ran: dict[Literal["NRCellDU", "NRCellCU", "GNBCUUPFunction", "PEE"], list[Measurement]]
    derived_kpis_clickhouse: list[DerivedKpi] = []
    vendor_ext: list[VendorExt] = []
    phase_v2_core: PhaseV2Core

    def measurement(self, obj_class: str, name: str) -> Measurement:
        for m in self.phase_v1_ran.get(obj_class, []):  # type: ignore[call-overload]
            if m.name == name:
                return m
        raise KeyError(f"{name} is not listed in pm.phase_v1_ran.{obj_class}")

    def locate(self, name: str) -> tuple[str, str, _Aggregated]:
        """(object class, pm_1m map column, entry) of a measurement or vendor extension."""
        for v in self.vendor_ext:
            if v.name == name:
                return v.object, "vendor_ext", v
        for cls_name, ms in self.phase_v1_ran.items():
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
        names = [k.num + k.den for kpi in self.derived_kpis_clickhouse for k in kpi.factors or []]
        entries: list[_Aggregated] = [*self.vendor_ext]
        entries += [m for ms in self.phase_v1_ran.values() for m in ms]
        names += [[e.ratio.num, e.ratio.den] for e in entries if e.ratio]
        for name in {n for group in names for n in group}:
            try:
                self.locate(name)
            except KeyError as err:
                errors.append(str(err).strip("'\""))
        if errors:
            raise ValueError("; ".join(sorted(errors)))
        return self


# --- root -------------------------------------------------------------------------------------


class KafkaOutput(Strict):
    bootstrap_servers: str
    topics: dict[str, str]
    key: Literal["meas_obj_ldn"]

    @field_validator("topics")
    @classmethod
    def _needed_topics(cls, v: dict[str, str]) -> dict[str, str]:
        missing = {"pm", "topology", "run"} - set(v)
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
    events: list[dict[str, Any]] = []
    faults: Loose
    pm: PmConfig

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
        if errors:
            raise ValueError("; ".join(errors))
        return self
