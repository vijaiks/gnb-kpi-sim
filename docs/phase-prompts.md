# Phase prompts for Claude Code

> **Historical prompts.** These are the prompts as written at the start of each phase. Some
> counter names have changed since (for example `RRU.PrbTotDl` → `RRU.PrbDl`,
> `TB.ErrTotalNbrDl` → `TB.ErrTotNbrDl`); see CHANGELOG.md for the current names.

Start a fresh Claude Code session for each phase, paste the prompt, and ask for a plan before any code.
After each phase: run tests, check "done when", commit, tick the checkboxes in the architecture doc.

---

## Phase 0: Foundations

Read CLAUDE.md. We are in Phase 0.
Set up the project skeleton only:
1. `pyproject.toml` (Python 3.11, deps: fastapi, pydantic>=2, numpy, pandas, clickhouse-connect, jsonschema; dev: pytest, ruff).
2. GitHub Actions workflow: ruff, pytest, docker build for `sim/`.
3. `deploy/helm/`: values files to install ClickHouse and Grafana on k3s (dev profile), plus a `Makefile` with `make up-dev` / `make down`.
4. A smoke test that loads `config/scenario-1.v2.json` and validates `schemas/samples/pm-record.sample.json` against the schema.
Show me the plan and file list first. Do not write simulator logic yet.

Done when: `pytest` passes, and Grafana can query a test table in ClickHouse.

---

## Phase 1: Simulator MVP

Read CLAUDE.md. We are in Phase 1.
Build the simulator package in `sim/`:
1. `sim/config`: pydantic models for scenario-1.v2.json; fail fast on invalid config.
2. `sim/topology`: expand `gnbs[].cell_groups` into 150 cells with DNs from `pm.dn_format` (NRCellDU and NRCellCU per cell, GNBCUUPFunction and PEE per gNB).
3. `sim/traffic`: per minute, active UEs and offered DL/UL load = persona diurnal profile (interpolated between hours) x weekend/holiday factor x lognormal noise (seeded).
4. `sim/engine` (statistical): load -> PRB usage (capped at carrier max_prb) -> SINR/CQI distribution -> throughput, delays, TB counts and errors. Keep the math in pure functions.
5. `sim/counters`: produce NRCellDU and NRCellCU records with these counters first:
   RRU.PrbUsedDl/Ul, RRU.PrbAvailDl/Ul, RRU.PrbTotDl/Ul, DRB.UEThpDl/Ul, RRC.ConnMean/Max,
   RRC.ConnEstabAtt/Succ, TB.TotNbrDl, TB.ErrTotalNbrDl, TB.ResidualErrNbrDl, CARR.WBCQIDist.
6. `sim/output`: validate each record against `schemas/pm-record.schema.json`, then insert into ClickHouse table `pm_1m` (create it in `clickhouse/migrations/001_pm_1m.sql`).
7. `sim/run.py`: CLI with `--mode backfill --days N`.
8. Tests: profile shape (business peak ~10:00, residential ~20:00), invariants from CLAUDE.md, same seed -> identical output.
Plan first, then implement step by step, running tests after each step.

Done when: a 7-day backfill loads, and a Grafana 24-hour PRB heatmap shows the expected persona peaks.

---

## Phase 2: Streaming pipeline

Read CLAUDE.md. We are in Phase 2.
1. Helm values for Strimzi Kafka (KRaft, 1 broker) and Apicurio; create topics from CLAUDE.md; register the PM JSON Schema.
2. Replace the direct ClickHouse writer with a Kafka producer to `ran.pm.v1` (key = meas_obj_ldn). Keep the ClickHouse writer as an option for tests.
3. ClickHouse: Kafka engine table + materialized view into `pm_1m`; rollups `pm_15m`, `pm_1h`.
4. KPI views with TS 28.554 formulas from `pm.derived_kpis_clickhouse` in the config.
5. Redis: latest record per DN; control channel `sim:control`; FastAPI control API (start, stop, speed, seed, status).
6. Real-time and accelerated modes.
7. Tests: record count per ROP equals object count; KPI views match a hand-computed example.
Plan first.

Done when: a 90-day accelerated run lands with zero missing records and KPI views are correct.

---

## Phase 3: Faults and full counter set

Read CLAUDE.md. We are in Phase 3.
1. `sim/faults`: random and scheduled faults from config (outage, sleeping cell, interference spike, transport bottleneck, gradual degradation). Publish start/end labels on `ran.event.v1`; add `active_faults` to records.
2. Remaining phase_v1_ran counters: mobility (MM.*), DRB.*, RACH.*, PEE.*, GNBCUUPFunction counters, distributions.
3. Stadium event and neighbour spillover from `events`.
4. List every counter with `verify_name: true` in a table for me to check against TS 28.552 before you finalise names.
5. Tests: faults reproduce with the same seed; outage -> availability drops and neighbours gain load.
Plan first.

Done when: 90 days of labelled history are reproducible.

---

## Phase 4: rApp interface and closed loop

Read CLAUDE.md. We are in Phase 4.
1. `data_api/`: FastAPI with `/datatypes`, `/kpi` (history from rollups), `/kpi/latest` (Redis), `/subscriptions` (topic + group info).
2. `rapps/energy_saving`: at night, find low-load n78 cells whose neighbours have headroom; publish sleep/wake actions to `rapp.action.v1`.
3. Simulator action handler: apply sleep (PEE power -> sleep value, traffic moved to neighbours) and wake.
4. `rapps/anomaly`: flag KPI values outside a seasonal band; report precision/recall against fault labels.
Plan first.

Done when: Grafana shows energy falling on slept cells and neighbour PRB rising in the next ROPs.

---

## Phase 5: Forecasting

Read CLAUDE.md. We are in Phase 5.
1. Deploy MLflow (Helm values).
2. `ml/dataset`: build features from `pm_15m` + events + topology into Parquet (hour, weekday, persona, lags, neighbour load, fault flags).
3. `ml/train`: seasonal naive, Holt-Winters, then global LightGBM for RRU.PrbTotDl and RRC.ConnMean at 1 h and 24 h horizons; log to MLflow.
4. `ml/forecast`: service that loads the registered model and publishes `ran.forecast.v1` hourly.
5. CronJob for weekly retraining.
Plan first.

Done when: LightGBM beats seasonal naive (MAE) on held-out weeks.

---

## Phase 6: Observability and hardening

Read CLAUDE.md. We are in Phase 6.
1. kube-prometheus-stack, Loki, Tempo values; OpenTelemetry SDK in every service.
2. Metrics: records produced per second, Kafka consumer lag, ClickHouse insert rate, API latency.
3. Alerts: consumer lag, simulator stopped, ClickHouse disk usage.
4. Umbrella Helm chart with dev and full profiles; `make up-full`.
5. README and runbook.
Plan first.

Done when: one command brings up the full platform and an injected failure fires an alert.
