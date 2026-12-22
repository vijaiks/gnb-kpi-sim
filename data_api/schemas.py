"""Record schemas from the schema registry, at the versions pinned in schemas/registry.json.

A registered version never changes (register-schemas refuses to overwrite one), so a schema
read once is cached for the life of the process. A registry that cannot be reached is a 503.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

from data_api.problems import unavailable
from sim.tools.schema_registry import Manifest, Registry, RegistryError

Fetch = Callable[[str, str, str], str]  # (group, artifact, version) -> content


def registry_fetch(url: str, timeout: float = 5.0) -> Fetch:
    reg = Registry(url, timeout=timeout)
    return reg.content


class SchemaCache:
    def __init__(self, manifest: Manifest, fetch: Fetch | None) -> None:
        self._m = manifest
        self._fetch = fetch
        self._cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def get(self, kind: str) -> dict[str, Any]:
        with self._lock:
            if kind in self._cache:
                return self._cache[kind]
        spec = self._m.artifacts[kind]
        if self._fetch is None:
            raise unavailable("schema-registry-unavailable", "no schema registry is configured")
        try:
            schema = json.loads(self._fetch(self._m.group, spec.artifact, spec.version))
        except (RegistryError, json.JSONDecodeError) as e:
            raise unavailable(
                "schema-registry-unavailable",
                f"cannot read {spec.artifact} version {spec.version} from the schema registry",
            ) from e
        with self._lock:
            self._cache[kind] = schema
        return schema
