# Contributing

Thanks for your interest. Issues and pull requests are welcome. For anything larger than a fix,
please open an issue first so the approach can be agreed before you write the code.

## Setup

- Python environments and dependencies use [uv](https://docs.astral.sh/uv/) only: `make install`
  (`uv sync --locked`). Never use `pip install` in this repo.
- Add or change a dependency with `uv add <pkg>` (or `uv add --dev <pkg>`), and commit
  `pyproject.toml` and `uv.lock` together.
- The cluster targets (`make up-dev`, `make e2e`) need Docker, kind, kubectl and helm; see the
  README for machine requirements.

## Before you open a pull request

- `make lint` (ruff check and format) and `make test` (pytest, fast suite) pass. CI also runs the slow tests
  (`make test-slow`) on every pull request.
- If you changed aggregation rules or KPIs in the config: `make gen-sql`, and commit the
  generated SQL.
- If you changed a schema in `schemas/`: `make schema-check` (it must stay BACKWARD
  compatible, or the PR must say why not).
- New behaviour has a test. Modelling choices go in `sim/engine/ASSUMPTIONS.md`.
- User-visible changes have a line under "Unreleased" in `CHANGELOG.md`.

## Reproducibility and the goldens

The same seed, config and `uv.lock` must give bit-identical output. Two goldens pin it:
`tests/golden/scn1-1d.json` (CI job `golden`) and `tests/data/phase2_checksums.json`.

- If your change is **not** meant to change the output, the goldens must pass unchanged.
- If it **is** meant to change the output (a model change, or a numpy minor-version bump), then
  regenerate both goldens in the same PR (`make golden-update`), say so in the PR description,
  and add a CHANGELOG note that runs made before the change are not reproducible after it.

numpy is capped below 2.5 on purpose ([docs/reproducibility.md](docs/reproducibility.md)).

## What protects what

Three checks protect three different things. **Apicurio** (BACKWARD rule, CI job
`schema-compat`, `make schema-check`) protects the *record structure*: required fields, types and
allowed keys of the JSON schemas in `schemas/`, so consumers can still read old records. It does
not see counter names or values: `measurements` is an open map, so a renamed counter or a changed
formula passes it. Those are protected by the **Phase 2 regression goldens**
(`tests/test_regression_phase2.py`: the Phase 2 counters of six days hash to the committed values
with faults and events off) and by **`gen_sql --check`** (the committed rollup and KPI SQL equals
what the config generates, so every produced counter has its rollup rule and every KPI its
formula). The **engine invariants** (`engine.consistency_checks`, every value of every record)
protect the physics: ranges, success <= attempts, distributions, energy identities.

## Project rules

- Measurement names follow 3GPP TS 28.552 exactly as listed in `config/scenario-1.v2.json`
  (`pm.phase_v1_ran`). Never invent 3GPP-looking names: non-standard values go in
  `vendor_ext` with a `VS.` prefix.
- KPIs (TS 28.554) are computed in ClickHouse views, not in the simulator.
- No hard-coded cell counts, PRBs or personas: read them from the config.
- **No Bitnami** charts or images anywhere. Use official upstream images, a project-owned chart
  in `deploy/helm/<service>`, or an upstream operator.
- Every pinned version (charts, images, plugins) lives in `deploy/versions.env` only.
- No passwords or other secrets in the repo, values files or command lines; secrets are created
  in the cluster by `deploy/scripts/ensure-secrets.sh`.
- `make migrate` and `make verify-dev` must stay safe to re-run, and `make down` must remove
  everything that `make up-dev` created.

`CLAUDE.md` holds the same rules in the form used by the coding assistant this project was
developed with.

## Licence

By contributing you agree that your contribution is licensed under the Apache License 2.0
(see `LICENSE`), as in section 5 of that licence.
