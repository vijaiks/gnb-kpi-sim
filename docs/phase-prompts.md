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

## Phase 5: Network realism and rApp coordination (v0.3.0)

Read CLAUDE.md. We are in Phase 5. Fix the two weaknesses of v0.2.0 the way a real network would,
and smooth operations. One PR per step; the criteria are fixed before any tuning.
0. Model, schema and migrations, before any dataset:
   a. NRCellRelation handover counters (`MM.HoExeIntraReq/Succ`, TS 28.552 5.1.1.6.2.1–2), intra-gNB
      only, carried in the parent NRCellCU record (`relations`, a documented transport deviation);
      every existing counter bit-identical. Per-relation failure variation and about 1 % problem
      relations (30–60 % failures) behind `engine.relation_variation`.
   b. Active UEs from served load (Little's law) behind `engine.active_ues` (default `"traffic"`),
      bounded (cap or abandonment); check the fault signatures at high load first; recalibrate.
      Time-boxed: if calibration overruns, ship it off and move it to v0.4.0.
   c. ClickHouse relation views and rollups, data API NRCellRelation type, materialized columns for
      the KPI counters (bytes read before and after).
   d. Interrupted runs marked on startup (`run_interrupted`), `make drop-run FORCE=1`.
1. Datasets: dev seed 42 (90 days and a 14-day baseline); blind seed 45 (90 days) and seed-46
   baseline (14 days), checked with `verify-run` only.
2. Sleeping-cell rApp 0.3.0: per-relation signal (handovers toward the silent cell fail), a live
   follow mode with the same alerts as a replay; tuned on seed 42; scored once on seed 45.
3. Coordination: the energy-saving rApp reads confirmed sleeping-cell alerts from `rapp.action.v1`
   only, wakes the sleeping neighbours of an alerted cell and sleeps none of them until it clears;
   tuned on seed 42; one closed-loop run on seed 46 with both rApps live, plus rApp 0.1.0 as the
   same-seed reference.
4. Performance: bytes read and `make e2e` figures. 5. Release v0.3.0.
Plan first.

Done when, fixed before tuning:
- Sleeping cell (seed 45): confirmed precision ≥ 0.80 and recall ≥ 0.90, median detection delay
  ≤ 5 min, false confirmations ≤ 0.5 per 1,000 cell-days; the fault count is published before
  scoring and every rate has a confidence interval.
- Energy saving (seed 46): S5 passes on every gNB-night; S1 ≥ 0.95 × rApp 0.1.0 on seed 46 with
  the v0.3.0 simulator; S2–S4 as in v0.2.0; no confirmed sleeping-cell alert on a cell in
  energy-saving sleep.

---

## Phase 6: Forecasting

Read CLAUDE.md. We are in Phase 6.
1. Deploy MLflow (Helm values).
2. `ml/dataset`: build features from `pm_15m` + events + topology into Parquet (hour, weekday, persona, lags, neighbour load, fault flags).
3. `ml/train`: seasonal naive, Holt-Winters, then global LightGBM for RRU.PrbTotDl and RRC.ConnMean at 1 h and 24 h horizons; log to MLflow.
4. `ml/forecast`: service that loads the registered model and publishes `ran.forecast.v1` hourly.
5. CronJob for weekly retraining.
Plan first.

Done when: LightGBM beats seasonal naive (MAE) on held-out weeks.

---

## Phase 7: Observability and hardening

Read CLAUDE.md. We are in Phase 7.
1. kube-prometheus-stack, Loki, Tempo values; OpenTelemetry SDK in every service.
2. Metrics: records produced per second, Kafka consumer lag, ClickHouse insert rate, API latency.
3. Alerts: consumer lag, simulator stopped, ClickHouse disk usage.
4. Umbrella Helm chart with dev and full profiles; `make up-full`.
5. README and runbook.
Plan first.

Done when: one command brings up the full platform and an injected failure fires an alert.
