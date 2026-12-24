# gNB KPI Simulator Platform

Synthetic 5G NR gNB performance data for rApps and forecasting models, running on a local k3s cluster.
The simulator generates 3GPP TS 28.552 counters from a 24-hour traffic model; ClickHouse computes TS 28.554 KPIs.

## Golden rules

- Work **one phase at a time** (see docs/phase-prompts.md). Do not build ahead of the current phase.
- **Plan first.** Propose the plan and file list before writing code, and wait for approval.
- The simulator **only produces** data. Consumers (ClickHouse, rApps, ML) never call into the simulator except through Kafka topics or the control API.
- PM records must conform to `schemas/pm-record.schema.json` before they are written or published:
  every value of every record passes the engine invariant checks (`engine.consistency_checks`),
  and the full JSON-schema check runs on all records (`--validate all`, used by the tests) or on a
  sample (`--validate sample`, the default: first ROP plus every 1000th record). A schema failure
  aborts the run.
- Use 3GPP TS 28.552 measurement names exactly as listed in `config/scenario-1.v2.json` (`pm.phase_v1_ran`). Never invent new 3GPP-looking names; non-standard values go in `vendor_ext` with a `VS.` prefix.
- KPIs (TS 28.554 formulas) are computed in ClickHouse views, not in the simulator.
- Runs must be reproducible: same `run.seed` + same config = identical output.

## Scenario 1 (source of truth: config/scenario-1.v2.json)

- 3 gNBs x 50 NR cells = 150 cells; personas: business, residential, transport_hub, stadium, rural
- Carriers: n78 TDD 100 MHz 30 kHz 273 PRB; n28 FDD 20 MHz 15 kHz 106 PRB
- Granularity 60 s; rollups 900 s and 3600 s in ClickHouse
- Managed objects: NRCellDU, NRCellCU, GNBCUUPFunction, PEE
- DN format and counter lists are in `pm.dn_format` and `pm.phase_v1_ran`
- Engine: statistical only (no slot-level scheduler in v1)
- 5G Core counters (`pm.phase_v2_core`) are disabled; do not implement until asked

## Tech stack

- Python 3.11+, FastAPI, pydantic v2, NumPy, pandas; pytest; ruff for lint and format
- uv for environments and dependencies; `uv.lock` pins every Python package (reproducible installs)
- Kafka (Strimzi, KRaft), Apicurio schema registry, ClickHouse, Redis, MLflow
- Prometheus, Grafana, Loki, Tempo, OpenTelemetry
- k3s + Helm; GitHub Actions for CI (local dev cluster today: kind, context `kind-dev`)

## Deployment rules

- **Bitnami is not allowed anywhere in this repo**: no Bitnami charts and no `bitnami/` or `bitnamilegacy/` images.
  This applies to every service (ClickHouse now, Redis in Phase 2, and anything later). Use official upstream images,
  a project-owned minimal chart in `deploy/helm/<service>`, or an upstream operator.
- Grafana and Loki come from the **grafana-community** charts (`oci://ghcr.io/grafana-community/helm-charts/...`),
  not the deprecated `grafana/helm-charts` repo.
- Every pinned version (chart versions, image tags, plugin versions) lives in **`deploy/versions.env`** only.
  Values files and charts never hard-code versions; the Makefile and CI pass them in.
- No passwords in values files or the repo: Secrets are created in-cluster by `deploy/scripts/ensure-secrets.sh`.
- `make migrate` and `make verify-dev` must stay safe to re-run; `make down` must remove everything it created.

## Repo layout

- `sim/` simulator package: `config/`, `topology/`, `traffic/`, `engine/`, `counters/`, `faults/`, `output/`, `api/`
- `clickhouse/migrations/` numbered SQL files (tables, materialized views, KPI views)
- `data_api/` DME-like REST API for rApps (phase 4; created then)
- `rapps/` one folder per rApp (phase 4; created then)
- `ml/` dataset builder, training, forecast service (phase 5; created then)
- `deploy/helm/` one chart per service + umbrella chart, `values-dev.yaml` and `values-full.yaml`
- `dashboards/grafana/` dashboard JSON
- `tests/` mirrors package layout

## Kafka topics

- `ran.pm.v1` (key: meas_obj_ldn, 6 partitions), `ran.event.v1` (fault labels only, the ML label stream),
  `ran.topology.v1` (compacted), `sim.run.v1` (run lifecycle events; fills `sim_runs`),
  `ran.forecast.v1`, `rapp.action.v1`

## Commands

- Install: `uv sync --locked` (or `make install`); Python version from `.python-version` (3.11)
- Test: `uv run pytest -q` (or `make test`): the fast suite; tests marked `slow` (full-day and
  multi-day runs) run with `make test-slow` / `make test-all`, and in the CI job `test-slow`
- Lint: `uv run ruff check . && uv run ruff format --check .` (or `make lint`)
- Add or change a dependency: `uv add <pkg>` / `uv add --dev <pkg>`, then commit `pyproject.toml` and `uv.lock` together.
  Never use `pip install` in this repo.
- Dev cluster: `make up-dev`, `make migrate`, `make verify-dev`, `make down` (see `make help`)
- Simulator service (phase 2): `make sim-up`, `make sim-ctl ARGS="start --run-id X --mode accelerated --speed max --days 90"`,
  `make pipeline-check RUN_ID=X`; rollup/KPI SQL is generated: `make gen-sql` after editing aggregation rules or KPIs
- Run simulator locally (phase 1): `uv run python -m sim.run --config config/scenario-1.v2.json --mode backfill --days 7`

## Coding conventions

- Type hints everywhere; pydantic models for config and records
- Pure functions for traffic and engine math so they are easy to unit test
- No hard-coded cell counts, PRBs or personas; always read from config
- Sanity invariants enforced in code and tests: 0 <= PRB% <= 100, success <= attempts,
  residual TB errors <= total TB errors <= total TBs, distribution bins >= 0

## Reference docs

- Specs: 3GPP TS 28.552 (measurements), TS 28.554 (KPIs)
