"""Schema validation of PM records before they are written.

Modes:
  all     every record is validated against schemas/pm-record.schema.json
  sample  all records of the first ROP, then every `sample_every`-th record (default)
  off     no schema validation
Independently of the mode, the engine checks the sanity invariants on every value of every
record (sim/engine/day.py::check_invariants, enabled by engine.consistency_checks).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator

Mode = Literal["all", "sample", "off"]


class SchemaValidationError(ValueError):
    """A PM record failed schema validation; nothing from its batch is written."""


@dataclass
class ValidationStats:
    checked: int = 0
    failures: int = 0


class RecordValidator:
    def __init__(self, schema_path: str | Path, mode: Mode = "sample", sample_every: int = 1000):
        if mode not in ("all", "sample", "off"):
            raise ValueError(f"unknown validation mode: {mode}")
        schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        self._v = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
        self.mode: Mode = mode
        self._every = sample_every
        self._seen = 0
        self.stats = ValidationStats()

    def check_rop(self, records: list[dict[str, Any]], rop_index: int) -> None:
        """Validate the records of one ROP according to the mode. Raises on the first failure."""
        for rec in records:
            n = self._seen
            self._seen += 1
            if self.mode == "off":
                continue
            if self.mode == "sample" and rop_index != 0 and n % self._every != 0:
                continue
            self.stats.checked += 1
            errors = sorted(self._v.iter_errors(rec), key=lambda e: list(e.path))
            if errors:
                self.stats.failures += 1
                e = errors[0]
                where = "/".join(str(p) for p in e.path) or "<record>"
                ident = f"{rec.get('meas_obj_ldn')} @ {rec.get('begin_time')}"
                raise SchemaValidationError(f"record {ident}: {where}: {e.message}")
