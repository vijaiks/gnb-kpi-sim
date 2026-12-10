"""Phase 0 smoke tests: the config loads and the PM record contract holds."""

from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

EXPECTED_SCENARIO_1_CELLS = 150  # scenario-level fact from CLAUDE.md, checked against the config


def _validator(schema: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def _base_name(measurement_key: str, known: set[str]) -> str | None:
    """Map 'DRB.UEThpDl.QOS.9' to its 28.552 base name 'DRB.UEThpDl' (longest known prefix)."""
    parts = measurement_key.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in known:
            return candidate
    return None


def test_scenario_cell_counts(scenario: dict[str, Any]) -> None:
    total = sum(g["count"] for gnb in scenario["gnbs"] for g in gnb["cell_groups"])
    assert total == EXPECTED_SCENARIO_1_CELLS


def test_scenario_references_resolve(scenario: dict[str, Any]) -> None:
    for gnb in scenario["gnbs"]:
        for group in gnb["cell_groups"]:
            assert group["persona"] in scenario["personas"], group["group_id"]
            assert group["carrier"] in scenario["carriers"], group["group_id"]


def test_personas_have_24_hour_profiles(scenario: dict[str, Any]) -> None:
    for name, persona in scenario["personas"].items():
        profile = persona["diurnal_profile"]
        assert len(profile) == 24, name
        assert all(0 <= v <= 1 for v in profile), name


def test_core_counters_disabled(scenario: dict[str, Any]) -> None:
    assert scenario["pm"]["phase_v2_core"]["enabled"] is False


def test_schema_is_valid_draft_2020_12(pm_schema: dict[str, Any]) -> None:
    Draft202012Validator.check_schema(pm_schema)


def test_sample_record_validates(pm_schema: dict[str, Any], pm_sample: dict[str, Any]) -> None:
    _validator(pm_schema).validate(pm_sample)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: r.__setitem__("unexpected_key", 1), id="unknown-top-level-key"),
        pytest.param(
            lambda r: r["measurements"]["CARR.WBCQIDist"].__setitem__(0, -1),
            id="negative-distribution-bin",
        ),
        pytest.param(lambda r: r.pop("meas_obj_ldn"), id="missing-required-field"),
        pytest.param(lambda r: r.__setitem__("meas_obj_class", "AMF"), id="unknown-object-class"),
    ],
)
def test_invalid_records_are_rejected(
    pm_schema: dict[str, Any], pm_sample: dict[str, Any], mutate: Any
) -> None:
    mutate(pm_sample)
    with pytest.raises(ValidationError):
        _validator(pm_schema).validate(pm_sample)


def test_sample_uses_only_configured_28552_names(
    scenario: dict[str, Any], pm_sample: dict[str, Any]
) -> None:
    obj_class = pm_sample["meas_obj_class"]
    known = {m["name"] for m in scenario["pm"]["phase_v1_ran"][obj_class]}
    unknown = [k for k in pm_sample["measurements"] if _base_name(k, known) is None]
    assert unknown == [], f"not in pm.phase_v1_ran.{obj_class}: {unknown}"


def test_sample_vendor_ext_uses_vs_prefix(pm_sample: dict[str, Any]) -> None:
    bad = [k for k in pm_sample.get("vendor_ext", {}) if not k.startswith("VS.")]
    assert bad == []
