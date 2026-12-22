"""sim/tools/schema_registry.py against an in-memory fake of the Apicurio v3 API."""

import json
import shutil

import pytest

from sim.tools.schema_registry import (
    Manifest,
    RegistryError,
    register,
    resolve,
    sha256,
)

from .conftest import REPO_ROOT

SCHEMAS = REPO_ROOT / "schemas"


class FakeRegistry:
    """version / content / create_version / set_rule like sim.tools.schema_registry.Registry."""

    def __init__(self):
        self.versions: dict[tuple[str, str, str], tuple[str, int]] = {}
        self.rules: dict[tuple[str, str], dict[str, str]] = {}
        self._next = 1

    def version(self, group, artifact, version):
        v = self.versions.get((group, artifact, version))
        return None if v is None else {"version": version, "globalId": v[1]}

    def content(self, group, artifact, version):
        return self.versions[(group, artifact, version)][0]

    def create_version(self, group, artifact, version, content):
        self.versions[(group, artifact, version)] = (content, self._next)
        self._next += 1
        return {"version": version, "globalId": self._next - 1}

    def set_rule(self, group, artifact, rule, config):
        self.rules.setdefault((group, artifact), {})[rule] = config


def test_manifest_covers_every_topic_schema_with_versions() -> None:
    m = Manifest.load(SCHEMAS / "registry.json")
    cfg = json.loads((REPO_ROOT / "config/scenario-1.v2.json").read_text())
    topics = cfg["output"]["kafka"]["topics"]
    assert m.group == "gnb-kpi-sim" and m.compatibility == "BACKWARD"
    assert set(m.artifacts) == {"pm", "event", "topology", "run", "action"}
    for kind, a in m.artifacts.items():
        assert a.artifact == f"{topics[kind]}-value"
        schema = json.loads((SCHEMAS / a.file).read_text())
        # draft-07: the newest draft Apicurio 3.x runs compatibility checks on
        assert schema["$schema"] == "http://json-schema.org/draft-07/schema#"
    assert (m.artifacts["pm"].version, m.artifacts["event"].version) == ("2", "1")


def test_register_is_strict_and_resolve_checks_content(tmp_path) -> None:
    from sim.tools.schema_registry import enable_rules

    m = Manifest.load(SCHEMAS / "registry.json")
    reg = FakeRegistry()
    log = register(reg, m, SCHEMAS)
    assert [line.split()[0] for line in log] == ["created"] * len(m.artifacts)
    assert all(line.startswith("unchanged") for line in register(reg, m, SCHEMAS))  # re-run
    enable_rules(reg, m)
    assert all(r == {"COMPATIBILITY": "BACKWARD"} for r in reg.rules.values())
    ids = resolve(reg, m, SCHEMAS)
    assert {k: r.global_id for k, r in ids.items()} == {
        "pm": 1,
        "event": 2,
        "topology": 3,
        "run": 4,
        "action": 5,
    }
    assert ids["pm"].sha256 == sha256((SCHEMAS / "pm-record.schema.json").read_text())
    # a changed file under an already registered version is refused, and not resolved
    changed = tmp_path / "schemas"
    shutil.copytree(SCHEMAS, changed)
    p = changed / "pm-record.schema.json"
    p.write_text(p.read_text().replace('"title"', '"description": "x", "title"', 1))
    with pytest.raises(RegistryError, match="give the changed schema a new version"):
        register(reg, m, changed)
    with pytest.raises(RegistryError, match="differs from pm-record"):
        resolve(reg, m, changed)
    with pytest.raises(RegistryError, match="not registered"):
        resolve(FakeRegistry(), m, SCHEMAS)
