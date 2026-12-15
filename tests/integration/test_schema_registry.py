"""Schema compatibility against a real Apicurio Registry 3.x (BACKWARD, schemas/registry.json).

Skipped unless APICURIO_IT_URL is set. Use a throwaway registry (artifacts and groups cannot be
deleted in a default Apicurio):
  CI:     job schema-compat (.github/workflows/ci.yml) starts one in a container
  local:  make schema-check
"""

from __future__ import annotations

import json
import os
import shutil

import pytest

from sim.tools.schema_registry import Manifest, Registry, main

from ..conftest import REPO_ROOT

pytestmark = [
    pytest.mark.apicurio,
    pytest.mark.skipif(not os.environ.get("APICURIO_IT_URL"), reason="APICURIO_IT_URL not set"),
]
SCHEMAS = REPO_ROOT / "schemas"


def mutated(tmp_path, change) -> str:
    d = tmp_path / "new"
    shutil.copytree(SCHEMAS, d)
    p = d / "pm-record.schema.json"
    s = json.loads(p.read_text())
    change(s)
    p.write_text(json.dumps(s, indent=2))
    return str(d)


def check(base, new) -> int:
    return main(
        ["check", "--url", os.environ["APICURIO_IT_URL"], "--base", str(base), "--new", new]
    )


def test_registry_is_apicurio_3() -> None:
    status, info = Registry(os.environ["APICURIO_IT_URL"]).call("GET", "/system/info")
    assert status == 200 and info["version"].startswith("3.")


def test_unchanged_and_compatible_changes_pass(tmp_path) -> None:
    assert check(SCHEMAS, str(SCHEMAS)) == 0

    def add_optional(s):
        s["properties"]["note"] = {"type": "string"}

    assert check(SCHEMAS, mutated(tmp_path, add_optional)) == 0


def test_breaking_change_fails(tmp_path, capsys) -> None:
    """Negative test of the CI check: dropping meas_obj_ldn (required, and old records carry it
    under additionalProperties: false) is not BACKWARD compatible."""

    def drop_ldn(s):
        s["required"].remove("meas_obj_ldn")
        del s["properties"]["meas_obj_ldn"]

    assert check(SCHEMAS, mutated(tmp_path, drop_ldn)) == 1
    assert "BREAKS  pm-record.schema.json" in capsys.readouterr().err


def test_new_required_property_fails(tmp_path) -> None:
    def add_required(s):
        s["properties"]["x"] = {"type": "string"}
        s["required"].append("x")

    assert check(SCHEMAS, mutated(tmp_path, add_required)) == 1


def test_manifest_versions_register_and_rules_apply() -> None:
    """Fresh registry: register + rules, twice (idempotent), then the rule is on every artifact."""
    url = os.environ["APICURIO_IT_URL"]
    assert main(["register", "--url", url, "--rules"]) == 0
    assert main(["register", "--url", url, "--rules"]) == 0
    reg, m = Registry(url), Manifest.load(SCHEMAS / "registry.json")
    for a in m.artifacts.values():
        assert reg.rules(m.group, a.artifact) == {"COMPATIBILITY": "BACKWARD"}
        assert reg.version(m.group, a.artifact, a.version) is not None
