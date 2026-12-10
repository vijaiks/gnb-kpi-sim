import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_json(rel_path: str) -> Any:
    return json.loads((REPO_ROOT / rel_path).read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def scenario() -> dict[str, Any]:
    return _load_json("config/scenario-1.v2.json")


@pytest.fixture(scope="session")
def pm_schema() -> dict[str, Any]:
    return _load_json("schemas/pm-record.schema.json")


@pytest.fixture
def pm_sample() -> dict[str, Any]:
    # Function scope: tests may mutate their copy.
    return _load_json("schemas/samples/pm-record.sample.json")
