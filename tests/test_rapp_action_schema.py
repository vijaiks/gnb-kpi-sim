"""schemas/rapp-action.schema.json (rapp.action.v1): the three record types, their required and
forbidden fields, and the deterministic ids (the samples are the test vectors)."""

from __future__ import annotations

import copy
import json
import uuid

import pytest
from jsonschema import Draft7Validator, FormatChecker

from .conftest import REPO_ROOT

SCHEMA = json.loads((REPO_ROOT / "schemas/rapp-action.schema.json").read_text())
VALIDATOR = Draft7Validator(SCHEMA, format_checker=FormatChecker())
SAMPLES = {
    name: json.loads((REPO_ROOT / f"schemas/samples/rapp-action.{name}.sample.json").read_text())
    for name in ("alert", "control", "control-result")
}
NS = uuid.uuid5(uuid.NAMESPACE_URL, "gnb-kpi-sim:rapp.action.v1")


def uid(*parts: str) -> str:
    """The id rule of the schema: uuid5 in NS of the fields joined by '|'."""
    return str(uuid.uuid5(NS, "|".join(parts)))


def errors(rec: dict) -> list[str]:
    return [e.message for e in VALIDATOR.iter_errors(rec)]


def test_schema_is_draft_07_and_valid() -> None:
    assert SCHEMA["$schema"] == "http://json-schema.org/draft-07/schema#"
    Draft7Validator.check_schema(SCHEMA)


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_samples_are_valid(name: str) -> None:
    assert errors(SAMPLES[name]) == []


def test_sample_ids_follow_the_id_rule() -> None:
    a, c, r = SAMPLES["alert"], SAMPLES["control"], SAMPLES["control-result"]
    assert a["action_id"] == uid(a["rapp_id"], a["rapp_version"], a["run_id"], a["target_dn"],
                                 a["action_type"], a["episode_start"])  # fmt: skip
    assert a["episode_id"] == uid(a["rapp_id"], a["rapp_version"], a["run_id"], a["target_dn"],
                                  "episode", a["episode_start"])  # fmt: skip
    assert c["action_id"] == uid(c["rapp_id"], c["rapp_version"], c["run_id"], c["target_dn"],
                                 c["action_type"], c["data_time"])  # fmt: skip
    assert c["episode_id"] == uid(c["rapp_id"], c["rapp_version"], c["run_id"], c["target_dn"],
                                  "episode", c["data_time"])  # fmt: skip
    # a result repeats its request's ids, rApp and data time
    for k in ("action_id", "episode_id", "action_type", "rapp_id", "target_dn", "data_time"):
        assert r[k] == c[k], k
    assert r["producer"] == "sim"


def mutate(name: str, **changes) -> dict:
    rec = copy.deepcopy(SAMPLES[name])
    for k, v in changes.items():
        if v is ...:
            rec.pop(k)
        else:
            rec[k] = v
    return rec


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        # alerts: episode fields required, control fields forbidden, alert action types only
        ("alert", {"episode_start": ...}),
        ("alert", {"confidence": ...}),
        ("alert", {"confidence": "maybe"}),
        ("alert", {"action_type": "cell_sleep"}),
        ("alert", {"status": "applied"}),
        ("alert", {"reason": "x"}),
        # control: reason and evidence required, results and alert fields forbidden
        ("control", {"reason": ...}),
        ("control", {"action_type": "sleeping_cell.detected"}),
        ("control", {"status": "applied"}),
        ("control", {"confidence": "confirmed"}),
        # results: from the simulator, applied <-> effective_rop, rejected <-> reject_reason
        ("control-result", {"producer": "energy-saving"}),
        ("control-result", {"status": ...}),
        ("control-result", {"effective_rop": None}),
        ("control-result", {"reject_reason": "too_late"}),
        ("control-result", {"status": "rejected"}),
        ("control-result", {"evidence": {}}),
        (
            "control-result",
            {"reject_reason": "cell_in_fault", "status": "rejected", "effective_rop": None},
        ),
        # common fields
        ("control", {"action_id": str(uuid.uuid4())}),  # not a uuid5
        ("control", {"episode_id": "x"}),
        ("control", {"record_type": "command"}),
        ("control", {"target_dn": ...}),
        ("alert", {"extra": 1}),
    ],
)
def test_invalid_records_are_rejected(name: str, changes: dict) -> None:
    assert errors(mutate(name, **changes)), changes


def test_a_rejected_result_is_valid_without_effective_rop() -> None:
    rec = mutate("control-result", status="rejected", effective_rop=None, reject_reason="too_late")
    assert errors(rec) == []


def test_in_fault_is_the_only_reject_reason_about_faults() -> None:
    """in_fault (P4.5) is the one result that reveals a fault to the rApp; the schema says so,
    and no other reason may depend on faults."""
    reasons = SCHEMA["properties"]["reject_reason"]["enum"]
    about_faults = [r for r in reasons if r and ("fault" in r or "sleeping_cell" in r)]
    assert about_faults == ["in_fault"]
    assert (
        "must not use control results as detector input"
        in (SCHEMA["properties"]["reject_reason"]["description"])
    )
    rec = mutate("control-result", status="rejected", effective_rop=None, reject_reason="in_fault")
    assert errors(rec) == []
