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

from jsonschema.validators import validator_for

Mode = Literal["all", "sample", "off"]


class SchemaValidationError(ValueError):
    """A PM record failed schema validation; nothing from its batch is written."""


@dataclass
class ValidationStats:
    checked: int = 0
    failures: int = 0


def schema_validator(schema: dict[str, Any]) -> Any:
    """Validator for the draft named in the schema's $schema (draft-07 for the record schemas:
    the newest draft Apicurio 3.x can run compatibility checks on), with format checks."""
    cls = validator_for(schema)
    cls.check_schema(schema)
    return cls(schema, format_checker=cls.FORMAT_CHECKER)


class RecordValidator:
    def __init__(self, schema_path: str | Path, mode: Mode = "sample", sample_every: int = 1000):
        if mode not in ("all", "sample", "off"):
            raise ValueError(f"unknown validation mode: {mode}")
        schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        self._v = schema_validator(schema)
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
                if "fault_id" in rec:  # a ran.event.v1 label
                    ident = f"label {rec['fault_id']} ({rec.get('phase')})"
                else:
                    ident = f"{rec.get('meas_obj_ldn')} @ {rec.get('begin_time')}"
                raise SchemaValidationError(f"record {ident}: {where}: {e.message}")
