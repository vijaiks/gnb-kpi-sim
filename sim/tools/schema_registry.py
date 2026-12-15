"""Apicurio Registry 3.x: register the record schemas, enable compatibility rules, resolve ids,
and check schema changes for compatibility.

    python -m sim.tools.schema_registry register --url http://localhost:18080 [--rules]
    python -m sim.tools.schema_registry check --url http://localhost:18080 --base DIR --new DIR

schemas/registry.json lists, per record kind, the artifact (<topic>-value), the schema file and
its version. Registration is strict: a missing version is created with exactly that version
string; a registered version must have byte-identical content (a changed file needs a new
version in the manifest), so a run can trust that (artifact, version) names one schema.

`check` registers the base schemas in a throwaway group, enables the manifest's compatibility
rule, then adds each new schema as the next version. Exit code: 0 compatible, 1 incompatible,
2 error (registry unreachable, schema the registry cannot process, ...). Groups and artifacts
cannot always be deleted (deletion is disabled by default), so run it against a throwaway
registry, never the shared one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
MANIFEST = REPO / "schemas" / "registry.json"
API = "/apis/registry/v3"


class RegistryError(RuntimeError):
    """The registry could not be used (unreachable, unexpected answer, content drift)."""


class IncompatibleSchema(RegistryError):
    """The registry's compatibility rule rejected a new schema version."""


@dataclass(frozen=True)
class ArtifactSpec:
    kind: str
    artifact: str
    file: str
    version: str


@dataclass(frozen=True)
class Manifest:
    group: str
    artifacts: dict[str, ArtifactSpec]
    compatibility: str

    @classmethod
    def load(cls, path: str | Path = MANIFEST) -> Manifest:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        arts = {k: ArtifactSpec(k, **v) for k, v in d["artifacts"].items()}
        return cls(d["group"], arts, d["compatibility"])


@dataclass(frozen=True)
class Resolved:
    """What a producer puts in the record headers for one kind."""

    group: str
    artifact: str
    version: str
    global_id: int
    sha256: str


def sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class Registry:
    """Minimal JSON client for the Apicurio v3 REST API (urllib, no extra dependency)."""

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        self._base = url.rstrip("/") + API
        self._timeout = timeout

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self._base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read().decode("utf-8"), e.code
        except (urllib.error.URLError, TimeoutError) as e:
            raise RegistryError(f"registry {self._base} unreachable: {e}") from e
        try:
            return status, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return status, raw  # version content is returned as is

    def version(self, group: str, artifact: str, version: str) -> dict[str, Any] | None:
        status, body = self.call("GET", f"/groups/{group}/artifacts/{artifact}/versions/{version}")
        if status == 404:
            return None
        _expect(status, body, "read version metadata")
        return body

    def content(self, group: str, artifact: str, version: str) -> str:
        path = f"/groups/{group}/artifacts/{artifact}/versions/{version}/content"
        req = urllib.request.Request(self._base + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError) as e:
            raise RegistryError(f"cannot read {group}/{artifact} version {version}: {e}") from e

    def create_version(
        self, group: str, artifact: str, version: str | None, content: str
    ) -> dict[str, Any]:
        """Create the artifact with this first version, or add the version to it."""
        ver: dict[str, Any] = {"content": {"content": content, "contentType": "application/json"}}
        if version is not None:
            ver["version"] = version
        status, body = self.call("GET", f"/groups/{group}/artifacts/{artifact}")
        if status == 404:
            status, body = self.call(
                "POST",
                f"/groups/{group}/artifacts",
                {"artifactId": artifact, "artifactType": "JSON", "firstVersion": ver},
            )
            _expect(status, body, f"create {group}/{artifact}")
            return body["version"]
        status, body = self.call("POST", f"/groups/{group}/artifacts/{artifact}/versions", ver)
        if status in (400, 409) and isinstance(body, dict) and body.get("causes"):
            causes = "; ".join(
                f"{c.get('description')} at {c.get('context')}" for c in body["causes"]
            )
            raise IncompatibleSchema(f"{artifact}: {causes}")
        _expect(status, body, f"add a version to {group}/{artifact}")
        return body

    def set_rule(self, group: str, artifact: str, rule: str, config: str) -> None:
        base = f"/groups/{group}/artifacts/{artifact}/rules"
        status, body = self.call("GET", base)
        _expect(status, body, f"read rules of {artifact}")
        if rule in body:
            status, body = self.call("PUT", f"{base}/{rule}", {"ruleType": rule, "config": config})
        else:
            status, body = self.call("POST", base, {"ruleType": rule, "config": config})
        _expect(status, body, f"set {rule}={config} on {artifact}")

    def rules(self, group: str, artifact: str) -> dict[str, str]:
        base = f"/groups/{group}/artifacts/{artifact}/rules"
        status, names = self.call("GET", base)
        _expect(status, names, f"read rules of {artifact}")
        out = {}
        for name in names:
            status, body = self.call("GET", f"{base}/{name}")
            _expect(status, body, f"read rule {name} of {artifact}")
            out[name] = body["config"]
        return out


def _expect(status: int, body: Any, what: str) -> None:
    if not 200 <= status < 300:
        detail = body.get("detail") if isinstance(body, dict) else body
        raise RegistryError(f"cannot {what}: HTTP {status}: {detail}")


def _read(root: Path, spec: ArtifactSpec) -> str:
    content = (root / spec.file).read_text(encoding="utf-8")
    json.loads(content)  # must be valid JSON
    return content


# --- operations ----------------------------------------------------------------------------------


def register(reg: Registry, m: Manifest, root: Path = REPO / "schemas") -> list[str]:
    """Create every missing manifest version; verify the registered ones are unchanged."""
    log = []
    for spec in m.artifacts.values():
        content = _read(root, spec)
        meta = reg.version(m.group, spec.artifact, spec.version)
        if meta is None:
            v = reg.create_version(m.group, spec.artifact, spec.version, content)
            log.append(f"created {spec.artifact} version {v['version']} (globalId {v['globalId']})")
            continue
        if sha256(reg.content(m.group, spec.artifact, spec.version)) != sha256(content):
            raise RegistryError(
                f"{spec.file} differs from registered {spec.artifact} version {spec.version}: "
                "give the changed schema a new version in schemas/registry.json"
            )
        log.append(
            f"unchanged {spec.artifact} version {spec.version} (globalId {meta['globalId']})"
        )
    return log


def enable_rules(reg: Registry, m: Manifest) -> list[str]:
    for spec in m.artifacts.values():
        reg.set_rule(m.group, spec.artifact, "COMPATIBILITY", m.compatibility)
    return [f"COMPATIBILITY={m.compatibility} on {s.artifact}" for s in m.artifacts.values()]


def resolve(reg: Registry, m: Manifest, root: Path = REPO / "schemas") -> dict[str, Resolved]:
    """Global id of every manifest version, after checking the registered content equals the
    local file (the producer must not label records with a schema it did not validate)."""
    out = {}
    for kind, spec in m.artifacts.items():
        content = _read(root, spec)
        meta = reg.version(m.group, spec.artifact, spec.version)
        if meta is None:
            raise RegistryError(
                f"{spec.artifact} version {spec.version} is not registered "
                "(run make register-schemas)"
            )
        if sha256(reg.content(m.group, spec.artifact, spec.version)) != sha256(content):
            raise RegistryError(
                f"registered {spec.artifact} {spec.version} differs from {spec.file}"
            )
        out[kind] = Resolved(
            m.group, spec.artifact, spec.version, int(meta["globalId"]), sha256(content)
        )
    return out


def check(reg: Registry, m: Manifest, base: Path, new: Path) -> list[str]:
    """Raise IncompatibleSchema listing every rejected schema; return the per-schema log."""
    group = f"compat-check-{uuid.uuid4().hex[:12]}"
    log, rejected = [], []
    for spec in m.artifacts.values():
        if not (base / spec.file).exists():
            log.append(f"new     {spec.file} (no base version)")
            continue
        old, cur = _read(base, spec), _read(new, spec)
        if sha256(old) == sha256(cur):
            log.append(f"same    {spec.file}")
            continue
        reg.create_version(group, spec.artifact, None, old)
        reg.set_rule(group, spec.artifact, "COMPATIBILITY", m.compatibility)
        try:
            reg.create_version(group, spec.artifact, None, cur)
            log.append(f"ok      {spec.file} ({m.compatibility})")
        except IncompatibleSchema as e:
            log.append(f"BREAKS  {spec.file}: {e}")
            rejected.append(str(e))
    if rejected:
        raise IncompatibleSchema("\n".join(log))
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sim.tools.schema_registry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register", help="register the manifest versions")
    r.add_argument("--url", required=True)
    r.add_argument("--rules", action="store_true", help="then enable the compatibility rule")
    c = sub.add_parser("check", help="check base -> new schema compatibility")
    c.add_argument("--url", required=True)
    c.add_argument("--base", required=True, type=Path)
    c.add_argument("--new", required=True, type=Path)
    for p in (r, c):
        p.add_argument("--manifest", type=Path, default=MANIFEST)
    a = ap.parse_args(argv)
    m, reg = Manifest.load(a.manifest), Registry(a.url)
    try:
        if a.cmd == "register":
            lines = register(reg, m, a.manifest.parent)
            if a.rules:
                lines += enable_rules(reg, m)
        else:
            lines = check(reg, m, a.base, a.new)
    except IncompatibleSchema as e:
        print(e, file=sys.stderr)
        return 1
    except RegistryError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
