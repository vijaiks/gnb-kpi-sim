# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- **Handover counters per neighbour relation** (ASSUMPTIONS.md C31): `MM.HoExeIntraReq` and
  `MM.HoExeIntraSucc` per NRCellRelation (TS 28.552 V18.6.0 5.1.1.6.2.1–2), one relation per
  neighbour (1,190 in scenario 1, all intra-gNB). They travel in the new `relations` array of
  each NRCellCU record, each with its own DN (`pm.dn_format.NRCellRelation`): a transport
  deviation, documented; records per minute stay 306. TS 28.552 has no intra-gNB failure
  measurement: failures are Req − Succ. Toward a cell with a `sleeping_cell` fault every
  handover fails; a cell in energy-saving sleep gets no attempts.
  - **No other value changed:** the relations are the existing allocation and outcome draws,
    and sum to the cell's counters (checked every minute). The golden check gains `pm_base`, the
    digest without the relation columns, which is unchanged from v0.2.0.
  - **Schema `ran.pm.v1-value` version 3** (BACKWARD): optional `relations`.
  - **ClickHouse migration 021:** `pm_1m.rel_ldn` and `rel_counters`, filled by the ingest view;
    also in the direct ClickHouse and Parquet outputs. Relation views and the data API type
    follow in P5.0 c.
- **Relation variation** (ASSUMPTIONS.md C32, `engine.relation_variation`, on in scenario 1): a
  fixed failure rate per relation, with about 1 % problem relations failing 30–60 % of
  handovers, from a new random stream; it changes only `MM.HoExeIntraSucc`.
- **Little's law for active UEs** (ASSUMPTIONS.md L8, `engine.active_ues`, `"littles_law"` in
  scenario 1; the default `"traffic"` reproduces v0.2.0 exactly, checked by a stored digest and
  the 6-day Phase 2 regression). Active UEs = arrivals × time in system; above a reference load
  of 70 % sessions last longer, by (1 − 0.7) / (1 − ρ) (processor sharing, ρ = load ÷ effective
  capacity capped at 0.95), at most 1.5 times; closed form per minute. Above 95 % load,
  sessions abandon: their volume is lost and their DRBs are released normally (no abnormal
  release).
  - **What changes:** active and connected UEs in loaded minutes (day 0: × 1.06 overall; busy-hour
    p90 per cell up to × 1.2), handover attempts, `DRB.SessionTime` and abnormal DRB releases with
    them (+9.8 % on day 0). RRC attempts, busy-hour PRB, UE throughput, RRC setup failures and
    night silence are unchanged; busy-hour abnormal DRB releases per session-minute (TS 28.554
    6.5.2) stay within 10 % of v0.2.0 (at most +9.4 %, stadium; as a percentage of established
    DRBs retained, −0.40 pp) (ASSUMPTIONS.md "Calibration: Little's law", which also compares the
    absolute counts with realistic ranges).
  - **Fault signatures:** interference spikes and transport bottlenecks now raise active UEs
    (× 1.49 and × 1.38 in the test windows) and connected UEs (docs/faults.md).
  - **New goldens** (`tests/golden/scn1-1d.json`): PM values change; the labels are unchanged.
  - New `engine.model` settings: `ue_stretch_rho_ref` (0.7), `ue_stretch_rho_max` (0.95),
    `ue_stretch_max` (1.5).
  - `python -m sim.calibrate` also reports busy-hour active UEs, RRC connected and UEs with
    buffered data (p50, p90) and DRB retainability per persona, as a rate and as a percentage.
- **Known deviation documented (README):** `DRB.MeanActiveUeDl/Ul` count users in an active
  data session, not the 3GPP UEs with DL data in the buffer; fix planned for v0.4.0
  (docs/backlog.md).
- **Relation views and data type** (P5.0 c): ClickHouse views `pm_relation_1m`,
  `pm_relation_15m` and `pm_relation_1h`, one row per NRCellRelation with its source and target
  cell (the target derived from the relation DN with the config's formats); `kpi_relation_15m`
  and `kpi_relation_1h`. Data API: data type `relation` and `GET /v1/relations` (1 min, 15 min,
  1 h; filters on source cell, target cell, DN, measurements); `/v1/kpi?level=relation`;
  `/v1/pm` NRCellCU records now carry their `relations` array. The rApp client may read
  `/v1/relations` (`/v1/faults` stays blocked).
- **Two operator KPIs:** `drb_retained_pct`, the share of established DRBs not released
  abnormally, (1 − `DRB.RelActNbr` / `DRB.EstabSucc`) × 100 (based on TS 28.554 6.5.2), and
  `relation_ho_success_rate`, `MM.HoExeIntraSucc` / `MM.HoExeIntraReq` × 100 per NRCellRelation
  (based on TS 28.554 6.6.1). New KPI config fields: `level: "relation"`, `complement`.
- **KPI input columns** (migration 007, generated): one `MATERIALIZED` column per counter a cell
  or gNB KPI reads (34), ZSTD; the KPI views read them instead of the whole maps. 90-day
  `kpi_15m`: 19.08 → 12.46 GiB read, 54 → 6.3 s once the columns are stored; disk +13.6 %.
  `make materialize-kpi-columns` stores them in runs written before the migration (about 70 s
  per 90-day run). Bucketed Map serialization (ClickHouse 26.8 `with_buckets`) was measured
  too: no fewer bytes read with 19–24 keys per map, and slower (docs/operations.md).
- **Grafana, Faults over KPIs:** table of the relations toward the selected cell with the most
  failed handovers over the time range.
- **Interrupted runs:** on startup the simulator service publishes `run_interrupted` (status
  `interrupted`) for every run its previous process left running (pod restart, OOMKilled, host
  reboot). Its run events carry the Kafka header `sim.origin: service`, so a backfill Job's runs
  are never marked. `make verify-run` fails such a run; `make drop-run` accepts it. Schema
  `sim.run.v1-value` version 5 (BACKWARD).
- **`make drop-run FORCE=1`** for a run left `running` with no final record: skips the
  run-status check only; lag 0 is still required and it refuses while the simulator runs that run.
- **Automatic consumer repair, recorded:** `make wait-ingested` (and drop-run, e2e) re-attaches a
  ClickHouse Kafka table that stays stuck or unassigned for 30 s; every re-attach, automatic or
  `make kafka-reattach`, is a row in `ingest_repairs` (migration 022), listed by verify-run and
  pipeline-check.
- **`make e2e CHAOS=1`** (before each release): the Kafka broker is frozen for 70 s and killed
  during a run (exact rows and verify-run PASS required), and the simulator process is killed
  mid-run (the run must end `interrupted`).

### Changed

- **Stuck ClickHouse Kafka consumers, root cause:** ClickHouse 26.8 destroys Kafka consumers
  without leaving the group (ClickHouse#104305); after a broker or ClickHouse restart under load
  the group kept rebalancing and tables were left without partitions (2026-12-29 `p5b-mem14`,
  reproduced in dev). Dev consumers now use a 10 s session (`kafka.client` in the ClickHouse
  chart; was 45 s): in two dev trials all partitions were back about 70 s after a broker kill,
  instead of tables left without any for 13 min; the automatic re-attach covers the rest (it
  repaired two tables in `make e2e CHAOS=1`). `make kafka-consumers` counts only live consumers (a destroyed consumer's row showed a
  stale assignment). docs/operations.md.
- **Kafka producer local queue 1 GiB → 256 MiB** (200,000 messages): during a 70 s broker
  outage at speed max the simulator was OOMKilled; a full queue now slows the run instead.

- **`make migrate` applies generated migrations last** (after every hand-written one), so the
  generated views and columns always see the final tables.
- **e2e:** the data API check also checks `/v1/relations`: three sample minutes, every cell's
  relations sum to its `MM.HoExeIntraReq/Succ`.
- **Phases renumbered:** Phase 5 is network realism and rApp coordination (v0.3.0), Forecasting
  moves to Phase 6, Observability and hardening to Phase 7 (CLAUDE.md, docs/phase-prompts.md,
  README roadmap).

## [0.2.0] - 2026-12-27

v0.2.0 adds a DME-like data API, two rApps scored once on held-out seeds, and a simulator
action handler that closes the loop between an rApp and the simulated network.

**Results, with the versions behind them** ([docs/rapps.md](docs/rapps.md)):

- **Sleeping-cell detection:** rApp 0.2.1, blind seed 44 (`p4-90d-s44`, 90 days, 28 faults).
  Confirmed alerts: precision 0.81, recall 0.89 (25 of 28 faults), 0.44 false confirmations
  per 1,000 cell-days, median detection delay 4 min. Every fault is flagged at least as
  `suspected`.
- **Energy saving:** rApp 0.1.0, blind seed 43 (`es-blind-s43`, 14 days), simulator before the
  `in_fault` alarm fix below. 9–11 % energy saved per full night (4.23 % over 14 days), no
  traffic lost, neighbour PRB at most 54 %, accessibility within tolerance. **Handover success
  fails on 1 of 45 gNB-nights:** sleeping neighbours concentrate handovers onto an undetected
  sleeping-cell fault. Re-evaluation with the fix and coordination between the two rApps, on
  seed 44, is planned for v0.3.0.

### Added

- **Control actions: energy-saving sleep** (`sim/actions/`, ASSUMPTIONS.md A1–A8,
  [docs/faults.md](docs/faults.md)). A paced run reads `cell_sleep` / `cell_wake` requests of
  its `run_id` from `rapp.action.v1`. Each request is decided at the first ROP not yet
  published and answered with a `control_result`. It is applied, or rejected as
  `unknown_cell`, `too_late`, `already_asleep`, `not_asleep`, `rate_limited` or the new
  `in_fault`. A repeated `action_id` is ignored.
  - **A sleeping cell:** stays available (`CellAvailNRCellDU` 100), has no PRBs, draws sleep
    power and reports the new vendor value `VS.EsSleepTime`. Its same-carrier neighbours take
    its load up to their headroom.
  - **Faults during sleep:** keep their labels. An outage wins over the sleep, and the cell
    goes back to sleep when the outage ends.
  - **Replay:** a run's action log (`make action-log`) replays bit-identically with
    `python -m sim.run --actions LOG` or `make sim-replay`.
  - **Runs without actions:** unchanged (goldens).
  - **Sleeping-cell scorer:** ignores the sleep minutes.
- **Energy-saving rApp 0.1.0** (`rapps/energy_saving`, [docs/rapps.md](docs/rapps.md)). It
  follows a paced run live and puts n78 capacity cells to sleep at night, when their load is low
  and at least 3 n78 neighbours with similar SINR can take it. n28 coverage cells never sleep.
  `make rapp-energy-saving`. Tuned on seed 42 only, with the success criteria S1–S5 fixed first.
- **Energy-saving scorer** (`scoring/energy_saving.py`, `make score-es`): energy saved, traffic
  lost, neighbour PRB, accessibility and handover success against the same seed without the
  rApp. Grafana dashboard "Energy saving".
- **Energy-saving blind result (seed 43, rApp 0.1.0):** energy saved 4.23 %, traffic lost
  −0.0032 %, maximum neighbour PRB 54.15 %, accessibility pass (0 of 45 gNB-nights).
  **Handover success fails: 1 of 45 gNB-nights** (gNB 1001, night 2026-01-08, −0.283 pp
  against a tolerance of 0.219 pp). Root cause: sleeping neighbours concentrate handovers onto
  an undetected sleeping-cell fault. A cell with a `sleeping_cell` fault stays a handover target
  where every handover fails, while an energy-saving sleep removes a cell from the targets, so
  the faulty cell's awake neighbours send it a larger share of their handovers. The development
  run (seed 42) failed the same way on one gNB-night. The blind result is reported as it came
  out; details in [docs/rapps.md](docs/rapps.md). Action logs and scores are in `results/`.
- **Overload wakes are never rate-limited:** a `cell_wake` whose reason is in
  `actions.overload_wake_reasons` (`neighbour_load_high`) skips the dwell-time check. Every
  `control_result` repeats its request's `reason`. Schema `rapp.action.v1` version 4
  (BACKWARD). The action log and replays carry the reason.
- **Energy-saving S4 / S5:** one-sided (only a drop fails). gNB-nights where a labelled fault
  is active on a sleeping cell are excluded and listed. The report states the false-failure
  chance.
- **`in_fault` only for alarmed faults** (after the blind run): a `cell_sleep` is rejected as
  `in_fault` only while a fault of a type in `actions.alarmed_fault_types` targets the cell
  (default `cell_outage` and `transport_bottleneck`, the faults an operator sees as alarms).
  `sleeping_cell`, `interference_spike` and `gradual_degradation` raise no alarm, so no
  `control_result` (and nothing `/v1/actions` serves) reveals them any more. Schema
  `rapp.action.v1` version 5 (description only). The blind seed-43 result above comes from
  the version before this fix.
- **`make e2e` checks the data API and the closed loop:** it deploys the data API on the
  fresh cluster and checks `/v1/datatypes`, `/v1/kpi`, `/v1/pm` (no labels) and `/v1/faults`
  with `DATA_API_EVALUATION` on and off. Then a paced run gets one `cell_sleep` and one
  `cell_wake` on an n78 cell with no fault; both must be applied, with `VS.EsSleepTime` on
  exactly the ROPs between. `make data-api-up DATA_API_EVALUATION=false` turns `/v1/faults`
  off. PASS in 25.5 min, 8.0 GiB peak ([docs/e2e.md](docs/e2e.md)).
- **Energy saving dashboard screenshot** in [docs/dashboards.md](docs/dashboards.md) and the
  README.
- **Pacing:** after a day is computed again for a control action, an accelerated run continues
  at its speed from that point instead of catching up in a burst.
- **Schema `rapp.action.v1` version 3** (BACKWARD): reject reason `in_fault`. It is the one
  reason that reveals an active fault, so rApps must not use control results as detector
  input.
- **[docs/r1-mapping.md](docs/r1-mapping.md):** how the data API and the Kafka topics map to the
  O-RAN R1 services (R1GAP ETSI TS 104 228 V11.0.0, R1AP ETSI TS 104 231 V8.0.0), and the
  gaps. `/v1/subscriptions` only lists delivery details: there is no per-consumer create or
  delete of data jobs as in a real DME.

- **Test: fault edges in non-UTC runs** (`tests/test_fault_edges.py`). In America/Los_Angeles and
  Asia/Tokyo, a sleeping cell across UTC midnight and an outage across local midnight (the
  run-day boundary): from 30 minutes before to 30 minutes after each fault, a minute shows the
  fault's counter effect (UEs, RRC attempts, PRB use, availability) if and only if it is
  labelled. Test only; output and goldens are unchanged.
- **Phase 4 action contract** (`schemas/rapp-action.schema.json`, registered as
  `rapp.action.v1-value` version 1 under BACKWARD). One topic, `rapp.action.v1`, with three
  record types: `alert` (sleeping-cell detected / cleared), `control` (cell sleep / wake) and
  `control_result` (the simulator's answer: applied or rejected). The ids are deterministic
  uuid5 values; samples in `schemas/samples/`.
- **ClickHouse `topology` and `rapp_actions`** (migrations 015–018), fed from
  `ran.topology.v1` and `rapp.action.v1` by two new consumer groups, `clickhouse-topology` and
  `clickhouse-rapp-action`. For a repeated `action_id`, `rapp_actions` keeps the first record.
  `drop-run` also deletes a run's topology and actions, and the consumer checks
  (`wait-ingested`, `verify-run`, `kafka-reattach`) cover the two new groups.
- **Data API** (`data_api/`, [docs/data-api.md](docs/data-api.md)): a read-only, DME-like
  REST API for rApps. It serves a data type catalogue with record schemas from the registry,
  Kafka subscriptions, runs, topology, 1-minute PM records, the newest PM record per object
  (Redis), KPIs per cell or gNB (15 min / 1 h, or the last closed period) and fault labels for
  scoring. Paths are under `/v1`. Lists use keyset pagination with an opaque page token (at
  most 10 000 rows a page), windows are at most 31 days, and errors are RFC 7807. PM records
  never carry `active_faults`. The OpenAPI document is committed (`data_api/openapi.json`) and
  checked in CI. It runs in namespace `data` (`make data-api-up`) as the ClickHouse user
  `data_api`: readonly, `SELECT` on `default` only, with query limits. Its password is in a
  Secret from `ensure-secrets.sh`. No authentication in dev.
- **Sleeping-cell rApp** (`rapps/sleeping_cell`, [docs/rapps.md](docs/rapps.md)): it replays a
  run through the data API and publishes `sleeping_cell.detected` / `.cleared` alerts on
  `rapp.action.v1`, sharing one `episode_id` per episode.
  - Signal (a): the cell is available but has no UEs and no RRC attempts for 5 minutes.
  - Signal (b): its neighbours' failed handovers are above a median + MAD baseline for the
    same hour of the week. With (b) the alert is "confirmed", without it "suspected".
  - It runs as a Job (`make rapp-sleeping-cell RUN_ID=...`) or locally.
- **rApp data API client** (`rapps/common/client.py`): it has no method for `/v1/faults` and
  refuses any path outside the ones rApps may read. `tests/test_rapps_no_labels.py` checks the
  client, the rApp sources and imports, and a full replay through the API.
- **`DATA_API_EVALUATION`** (chart value `evaluation.enabled`, default on): when off,
  `/v1/faults` answers 404 `evaluation-disabled` and the `fault` data type is not listed.
- **Data API `/v1/actions`:** the `rapp.action.v1` records in `rapp_actions` (alerts, control
  requests and control results), paged by `data_time`, filtered by rApp, record type, action
  type and target DN. The rApp client has an `actions()` method.
- **Scoring** (`scoring/`, `make score-rapp RUN_ID=... LABEL=...`, [docs/rapps.md](docs/rapps.md)):
  it scores the sleeping-cell rApp's alerts against the fault labels. For confirmed, suspected
  and all alerts it reports precision, recall, F1, false alarms per 1,000 cell-days,
  duplicates, missed faults, and the detection and clearing delay (median, p90, max). It
  reports development numbers on p4-90d (seed 42) and blind numbers on p4-90d-s43 (seed 43,
  same settings). Blind result: confirmed precision 1.0 on held-out seed 43, recall 0.31;
  every fault flagged at least as suspected; suspected false alarms 34 per 1,000 cell-days,
  all at 00:00–05:59 local and 81% on rural cells; detection delay 4 min.
- **Sleeping-cell rApp 0.2.1: signal (c), "silent while it should be busy".** The cell's own
  mean RRC attempts per minute in that hour of the week (last 4 weeks) make K silent minutes
  improbable: e^(−λK) < α = 1e-5, tuned on p4-90d only. An episode is confirmed when (b) or
  (c) holds. On a held-out run (seed 44): 89% of sleeping cells confirmed within 4 minutes,
  at 81% precision (0.44 false confirmations per 1,000 cell-days).
  `suspected` is a watch list (about 40 false alerts per 1,000 cell-days); only `confirmed` is
  an alarm. See [docs/rapps.md](docs/rapps.md).
- **Topology carries the site time zone** (`timezone`, IANA; topology schema version 3,
  optional field; ClickHouse migration 019; `/v1/topology`). `make topology-republish
  RUN_ID=...` publishes an older run's topology again to fill it in (same config hash only).
- **`make rapp-actions-drop RUN_ID=... RAPP=...`:** deletes one rApp's records of one run from
  `rapp_actions` before a replay of the same rApp version with other settings.
- **Faults over KPIs dashboard: rApp episodes** as annotations, from `episode_start` to the
  `cleared` alert, one colour per confidence.
- **Faults over KPIs dashboard:** two cell panels, "Active UEs (DRB.MeanActiveUeDl)" and
  "RRC attempts (RRC.ConnEstabAtt)", from the `pm_15m` / `pm_1h` rollups (Rollup variable) of
  the cell's DU and CU DN, with the same fault shading. A sleeping cell shows 0 on both.

### Changed

- **Simulator pod memory limit 2 GiB** (was 1536 MiB): a replay of a 14-day action log at
  speed max peaks at about 1.5 GiB and was OOMKilled at the old limit
  ([docs/operations.md](docs/operations.md)).
- **Fast and slow tests.** 20 tests that simulate full days or several days are marked `slow`.
  `pytest` and `make test` skip them and run the rest on several workers (pytest-xdist; about
  2 minutes instead of 18 locally). `make test-slow` / `make test-all` run them. In CI, the
  `test` jobs run the fast suite, and a new required job `test-slow` runs the slow tests on
  every pull request; a nightly schedule runs every job, with the slow tests on Python 3.11
  and 3.12.
- **Action ids include the rApp version** (rapp.action.v1 schema version 2; only the id rule in
  the descriptions changed, so it stays BACKWARD-compatible): action_id and episode_id are
  uuid5 of `rapp_id|rapp_version|run_id|...`. `rapp_actions` is rebuilt with the key
  (run_id, rapp_id, rapp_version, action_id, record_type) (migration 020), `/v1/actions`
  filters on `rapp_version`, and the scorer takes `--rapp-version` (`RAPP_VERSION=` in
  `make score-rapp`). Two versions of an rApp replayed on one run no longer collide. Records
  written earlier keep their ids.
- **Sleeping-cell baselines use the cell's local hour of the week** (from `/v1/topology`),
  not UTC: traffic follows local time, and the 90-day runs cross the DST change of 2026-03-08.
  The rApp refuses cells without a time zone.
- **httpx is a runtime dependency** (the rApp client); it was a dev dependency.
- **Newest PM record in Redis after a speed change.** A run started at max speed and slowed
  down through the control API now writes `pm:latest:*` once it is paced. Before, only runs
  started paced did.
- **Consumer lag of an empty topic.** `kafka-consumers.sh` counts a partition that has never
  held a record (no committed offset, log end 0) as lag 0, instead of unknown. Before this, a
  topic with no records yet, such as `rapp.action.v1`, made `wait-ingested` and `verify-run`
  fail.
- **Docs: faults.** `docs/faults.md` has a fault signature table (KPI signature and detection
  difficulty per fault type), a note on the degradation rate, and a note on how a sleeping cell
  (a fault) differs from the planned energy-saving sleep of v0.2.0. The README says the same in
  one sentence, and the 0.2.0 roadmap row names the energy-saving sleep. The fault type name
  `sleeping_cell` is unchanged.

## [0.1.0] - 2026-12-17

First public release. A statistical simulator produces 3GPP TS 28.552 PM counters for
3 gNBs × 50 NR cells (306 records per minute) from a persona-based 24-hour traffic model, with
random and scheduled faults whose labels are published alongside the data. Kafka carries the
records into ClickHouse, where rollups and TS 28.554 KPIs are SQL views and Grafana shows KPIs
with the fault periods. `make e2e` builds the whole platform on a throwaway kind cluster and
verifies a 7-day run; the same seed, config and `uv.lock` give bit-identical output on x86_64
(with or without AVX-512) and ARM64.

### Added

- **Open-source release files:** Apache-2.0 `LICENSE` and `NOTICE`, `SECURITY.md`,
  `CONTRIBUTING.md`, `CITATION.cff`; a public README (architecture, quick start, 3GPP scope and
  known deviations, roadmap). The history was imported from the private development repo.
- **`make cluster-dev` and `make wait-ingested`:** create the kind dev cluster from
  `deploy/kind/dev.yaml` with the pinned node image (no-op if it exists), and wait until a run
  has finished and is fully ingested. The README quick start uses both.
- **CI workflow `links`:** lychee (pinned in `deploy/versions.env`) checks every Markdown link,
  file and anchor offline on each PR and push, and external URLs weekly.
- **Stuck Kafka consumer detection:** `make kafka-consumers` shows lag and assigned partitions
  per ClickHouse consumer group; `wait-ingested`, `verify-run` and `pipeline-check` name a stuck
  or unassigned group, and `make kafka-reattach` repairs it (docs/operations.md, Troubleshooting).
- **`make e2e`:** from zero on a throwaway kind cluster (`kind-e2e`) to a verified 7-day run
  (3,084,480 rows, `verify-run` including labels) and back (`make down`, cluster deleted); refuses
  while the dev cluster runs unless `STOP_DEV=1`; prints step times, total time, peak RAM and disk.
- **CI job `golden` and `--output parquet`:** a 1-day Parquet run, schema-validated, read back
  and compared by canonical checksum with `tests/golden/scn1-1d.json` (`make golden-check`,
  `make golden-update`).
- **`make down` no longer hangs on Kafka topics:** they are deleted while the topic operator
  still runs, and any left-over Strimzi finalizers are cleared before the CRDs are deleted.
- **Phase 3: faults, scenario events and the remaining NR cell counters.**
  - Fault injector (random and scheduled faults) and scenario events (stadium match, outage
    spillover); fault effects on traffic and on the radio engine.
  - NRCellDU: MCS, PRB and CQI distributions, UL TB counters, active UE max, RLC and air-interface
    delays, cell availability, RACH preambles (including `RACH.PreambleDedCell`).
  - NRCellCU: UE context and DRB setup, DRB releases and session time, RRC re-establishment,
    intra- and inter-gNB handovers, PDCP SDU volume.
  - KPI views `total_drb_accessibility`, `drb_retainability`, `ho_success_rate`,
    `cell_availability`, `ul_residual_bler`.
  - Vendor counters `VS.RACH.PreambleACellCnt/BCellCnt/DedCellCnt`: raw preamble counts per ROP
    behind the integer per-second means `RACH.Preamble*Cell`.
  - GNBCUUPFunction records (`DRB.PdcpSduDelayDl`, vendor `VS.PdcpSduNbrDl`) and PEE records
    (`PEE.AvgPower/MinPower/MaxPower/Energy`) per gNB: 306 records per ROP in scenario 1
    (was 300).
  - Fault and scenario labels on `ran.event.v1` (start / end, truncated at the stop time) and
    `active_faults` in every PM record.
  - CI job `schema-compat`: schema changes vs the base under BACKWARD in a throwaway Apicurio,
    with a negative test; `make schema-check` runs the same locally.
  - ClickHouse `ran_events` (from `ran.event.v1`), the parameterized views `fault_periods` and
    `fault_label_mismatch`, and label checks in `make verify-run` (start + end per fault,
    `active_faults` = labels).
  - KPI views `dl_delay_du` (28.554 6.3.1.3.1) and `high_load_ratio` (6.4.10) per cell, and
    the gNB-level views `kpi_gnb_15m` / `kpi_gnb_1h` with `integrated_dl_delay` (6.3.1.2.1)
    and `data_energy_efficiency` (6.7.1). Every configured KPI is now available.
  - Grafana dashboard "Faults over KPIs": KPI panels per cell and gNB on the parameterized
    views, fault periods as region annotations coloured by type, fault table with
    `label_status`, Run → gNB → Cell variables and a "Run span" link.
  - One-cell KPI views `kpi_cell_15m` / `kpi_cell_1h` (parameters `du_ldn`, `cu_ldn`): a 1-day
    query for one cell reads 5,120 rows instead of 709,632.
  - `make drop-run` waits for the run to finish (sim.run.v1 end record in `sim_runs`) and for
    lag 0 on all three ClickHouse consumer groups (`TIMEOUT`, default 120 s), else refuses.
- **Phase 2: streaming pipeline.**
  - **Kafka:** 4.3.2 in KRaft mode, run by Strimzi 1.3.1. Topics: `ran.pm.v1` (6 partitions,
    key `meas_obj_ldn`), `ran.topology.v1`, `sim.run.v1`, `ran.event.v1`, `ran.forecast.v1`
    and `rapp.action.v1`.
  - **Apicurio 3.3.6:** a schema registry that stores its data in Kafka. It holds the
    pm-record, topology-record and run-event schemas.
  - **Redis 8.12.2:** holds the latest record per DN in realtime mode.
  - **Kafka producer:** idempotent, `acks=all`, zstd compression. Run lifecycle events,
    including `speed_changed`, are published on `sim.run.v1`.
  - **ClickHouse ingestion:** a Kafka engine table feeds `pm_1m`. Messages that can't be read
    go to the error table `pm_kafka_errors`, classified as parse or server errors (counts in
    `pm_kafka_error_counts`). `sim_runs` is filled from `sim.run.v1`.
  - **Rollups and KPI views:** `pm_15m` and `pm_1h` roll up each counter by its aggregation
    rule. `kpi_15m` and `kpi_1h` compute KPIs as ratios of sums. All four are generated from
    the config. UE throughput is computed exactly as volume over time, using the vendor
    counters `VS.ThpVol*` and `VS.ThpTime*`.
  - **Control API** (FastAPI): start, stop, status, speed, seed and run_id; modes backfill,
    accelerated and realtime.
  - **Make targets:**
    - simulator service: `sim-up`, `sim-ctl`;
    - checks: `verify-run` (PASS/FAIL), `pipeline-check`;
    - maintenance: `replay-errors`, `drop-run`, `register-schemas`, `gen-sql`,
      `test-integration`.
  - **CI:** an integration job runs the tests against a real ClickHouse.
- **Phase 1: simulator MVP.**
  - A statistical traffic and radio model for 150 NR cells (5 personas). It produces
    TS 28.552 counters for NRCellDU and NRCellCU at 1-minute granularity.
  - Per-cell variation drawn from the seed, so cells in the same group differ.
  - A calibrated busy-hour PRB spread, with assumptions documented in
    `sim/engine/ASSUMPTIONS.md`.
  - Record validation against `schemas/pm-record.schema.json`.
  - A ClickHouse writer and `sim_runs` with a config hash per run.
  - A backfill Job and a Grafana PRB dashboard.
- **Phase 0: project skeleton.**
  - Python 3.11 with uv, ruff and pytest; GitHub Actions CI.
  - A dev cluster on kind with ClickHouse (project-owned chart) and Grafana (grafana-community
    chart).
  - All versions pinned in `deploy/versions.env`; Secrets created in the cluster.
  - Make targets `up-dev`, `migrate`, `verify-dev` and `down`.

### Changes during development (before the first public release)

These changes were made between internal development phases. They matter only for data,
clusters or code from development snapshots; if you start with 0.1.0 you can skip this section.
Data from runs made before 0.1.0 is not supported: regenerate it from the seed and config.

- **Counter names follow TS 28.552 V18.6.0 (Phase 3).**
  - `TB.ErrTotalNbrDl` is now `TB.ErrTotNbrDl` (5.1.1.7.4), and `TB.ErrTotalNbrUl` is now
    `TB.ErrTotNbrUl` (5.1.1.7.9). The spec defines `.X` sub-counters per MCS index; the
    simulator reports the total over X under the base name.
  - `CellUnavailableTime` (not a TS 28.552 measurement) is replaced by `CellAvailNRCellDU`
    (5.1.4.1.4, % of the ROP). Cell availability over a period = sum / ROP count.
  - `DRB.PdcpSduVolumeDL/UL` move from GNBCUUPFunction to NRCellCU (5.1.2.1.1.1 / 5.1.2.1.2.1).
  - `RRU.PrbTotDl/Ul` are now `RRU.PrbDl/Ul` (5.1.1.2.1/2; earlier releases used the "Tot"
    names). `RRU.PrbTotDlDist` (5.1.1.2.3) keeps its name.
- **Rollups (Phase 3).** `pm_15m` / `pm_1h` values are `Nullable(Float64)`: `ratio_of_sums` and
  the new `weighted_avg` rule give NULL (was NaN) when the denominator is 0. `RRU.PrbDl/Ul` roll
  up weighted by PRBs available, so outage minutes drop out.
- **Record schemas and Kafka headers (Phase 3).**
  - The JSON schemas use draft-07 (was 2020-12): Apicurio 3.x cannot run compatibility checks
    on 2020-12 schemas. PM schema version 2: vendor_ext keys must start with `VS.`.
  - `schemas/registry.json` pins the registered version of each schema (pm 2, event 1,
    topology 2, run 3); `make register-schemas` creates missing versions, refuses a changed file
    under a registered version, and enables the BACKWARD compatibility rule on every artifact.
  - Kafka headers follow the Apicurio 3.x serde names: `apicurio.value.globalId` (8-byte
    big-endian long) and `apicurio.value.version` are new; Java consumers set
    `apicurio.registry.use-id=globalId`.
  - The Kafka output reads the registry from `SCHEMA_REGISTRY_URL` (set by the Helm chart:
    strict, ids resolved and content checked at start). Unset, records carry only
    `schema.sha256` and one warning is logged; validation against the local schema files is the
    same. `output.kafka.topics.event` is required.
- **Active UEs are integers (model change).** The traffic model's mean active UEs drive a
  per-second M/M/∞ process per cell (sessions of mean `engine.model.active_session_s` = 20 s);
  `DRB.MeanActiveUeDl/Ul` are means of 60 integer samples (0 only when all are 0) and
  `DRB.MaxActiveUeDl/Ul` their maxima. Offered load, connections and RRC attempts follow the
  sampled UEs, so quiet cells have truly silent minutes (0 UEs, 0 RRC attempts). Every counter
  that depends on active UEs changes: runs made before are not comparable; the goldens
  (`tests/data/phase2_checksums.json`, `tests/golden/scn1-1d.json`) are regenerated. Outage-start
  DRB releases use the sampled UEs of the minute before. ASSUMPTIONS L7, C16, C27.
- **Lower night floor for rural, residential and business (config).** Local hours 01–05 of
  `diurnal_profile` are scaled by 0.5 (rural), 0.4 (residential) and 0.2 (business); transport
  hub, stadium and all other hours are unchanged. Healthy quiet cells now have silent streaks of
  5 minutes or more (per 1,000 cell-days over 90 days: rural 84, residential 9.9, business 6.0),
  which the old floor never produced. Night load, PRB and energy fall. Calibrated with the new
  `python -m sim.tools.calibrate_night_floor`; ASSUMPTIONS T3a and "Calibration: night floor".
- **Same output on AVX-512 CPUs.** numpy's AVX-512 versions of `exp`/`log`/`log1p`/`log10` are
  not bit-identical to the AVX2 and ARM64 ones, so the same seed gave other output on AVX-512
  machines (found when the CI `golden` job landed on AMD EPYC 9V45 and Intel Xeon 8573C runners).
  `import sim` now turns those numpy dispatch targets off (`NPY_DISABLE_CPU_FEATURES`, x86_64
  only) and data generation stops if numpy was imported before `sim`. Output on AVX2 x86_64 and
  ARM64 is unchanged. New `python -m sim.tools.fp_probe`; ASSUMPTIONS T5a.
- **numpy is kept below 2.5 (`numpy>=2.4.6,<2.5`).** `uv.lock` resolved numpy 2.4.6 on
  Python 3.11 but 2.5.5 on 3.12, which samples some distributions differently, so the same seed
  gave other values on 3.12. Reproducibility means the same seed, config and `uv.lock`; moving to
  numpy 2.5 must regenerate the goldens in the same PR. `run_started` on `sim.run.v1` now
  carries `runtime` (Python and numpy versions); run-event schema version 4.
- **Config `schema_version` is now 2.3 (Phase 3).**
  - `faults` and `events` are typed and validated. Scheduled fault times without an offset are
    local time in `run.timezone`; times in a DST gap or overlap are rejected.
  - New aggregation rule `weighted_avg` (with `weight`); distributions declare `bin_count`;
    MCS distributions declare their TS 38.214 MCS table.
  - KPIs have a `level` (cell or gnb); a factor can divide by the ROP count (`per_rop`).
  - KPIs can also be a sum of weighted means (`terms`) or a share of distribution samples
    (`bin_share`). `kpi_catalog` has a new `level` column.
  - The `RRU.PrbAvailDl/Ul` rollup is now the mean over the period (was the last value).
  - `data_energy_efficiency` is in bit/J (TS 28.554 6.7.1), was Mbit/kWh.
- **KPI and rollup views now take parameters (Phase 2).** `pm_15m`, `pm_1h`, `kpi_15m` and `kpi_1h`
  are parameterized views. Every query must pass `run_id`, `from` and `to`:

  ```sql
  SELECT * FROM default.kpi_15m(run_id = 'scn1-90d', from = '2026-02-01 08:00:00', to = '2026-02-02 08:00:00');
  ```

  `from` is inclusive and `to` exclusive, on `begin_time` (UTC). A query without the
  parameters fails. The filters are applied to `pm_1m`, so a 1-day query for 150 cells reads
  about 0.71M of 38.9M rows instead of 14.8M.
- **Existing dev clusters must be recreated with `make down` and then `make up-dev` (Phase 2).**
  The ClickHouse disk grew to 20Gi, and Kafka (Strimzi) and its CRDs were added.
- **`pm_1m` was rebuilt (Phase 2).**
  - It is now a ReplacingMergeTree sorted by `(run_id, meas_obj_class, meas_obj_ldn, begin_time)`.
  - It has 512-row granules and a minmax index on `begin_time`.
  - Phase 1 rows are not migrated; they can be regenerated from the seed and config.
- **Config `schema_version` is now 2.2 (Phase 2).**
  - `rrc_conn_per_active_ue` moved from the engine model to each persona.
  - Every counter has an aggregation rule.
  - KPIs have structured factors.

[Unreleased]: https://github.com/vijaiks/gnb-kpi-sim/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/vijaiks/gnb-kpi-sim/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/vijaiks/gnb-kpi-sim/releases/tag/v0.1.0
