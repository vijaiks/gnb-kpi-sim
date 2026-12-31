"""The committed data_api/openapi.json matches the app (python -m data_api.openapi)."""

from __future__ import annotations

import json

from data_api.openapi import OUT, main, render


def test_committed_openapi_is_up_to_date() -> None:
    assert main(["--check"]) == 0, "run: uv run python -m data_api.openapi"


def test_check_fails_on_a_stale_file(tmp_path) -> None:
    stale = tmp_path / "openapi.json"
    stale.write_text("{}\n")
    assert main(["--check", "--out", str(stale)]) == 1
    assert main(["--check", "--out", str(tmp_path / "missing.json")]) == 1


def test_document_paths_and_problem_responses() -> None:
    doc = json.loads(render())
    assert doc == json.loads(OUT.read_text())
    paths = set(doc["paths"])
    assert paths == {
        "/v1/datatypes",
        "/v1/datatypes/{datatype_id}",
        "/v1/datatypes/{datatype_id}/schema",
        "/v1/subscriptions",
        "/v1/runs",
        "/v1/topology",
        "/v1/pm",
        "/v1/pm/latest",
        "/v1/relations",
        "/v1/kpi",
        "/v1/faults",
        "/v1/actions",
    }
    for path, ops in doc["paths"].items():
        assert path.startswith("/v1/")
        for op in ops.values():
            for status in ("400", "404", "503"):
                assert "application/problem+json" in op["responses"][status]["content"], path
    pm_params = {p["name"] for p in doc["paths"]["/v1/pm"]["get"]["parameters"]}
    assert {"run_id", "from", "to", "page_token", "limit"} <= pm_params
    limit = next(p for p in doc["paths"]["/v1/pm"]["get"]["parameters"] if p["name"] == "limit")
    assert limit["schema"]["maximum"] == 10_000
