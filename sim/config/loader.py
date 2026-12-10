"""Load and validate the scenario config; fail fast with a readable list of problems."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from sim.config.models import Scenario


class ConfigError(ValueError):
    """Raised when the scenario config cannot be read or is invalid."""


def _format(err: ValidationError) -> str:
    lines = []
    for e in err.errors():
        loc = ".".join(str(p) for p in e["loc"]) or "<root>"
        lines.append(f"  - {loc}: {e['msg']}")
    return "\n".join(lines)


def parse_scenario(data: dict) -> Scenario:
    try:
        return Scenario.model_validate(data)
    except ValidationError as err:
        raise ConfigError(
            f"invalid scenario config ({err.error_count()} problem(s)):\n{_format(err)}"
        ) from None


def load_scenario(path: str | Path) -> Scenario:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {p}") from None
    except json.JSONDecodeError as err:
        raise ConfigError(f"config file is not valid JSON: {p}: {err}") from None
    return parse_scenario(data)
