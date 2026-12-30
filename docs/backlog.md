# Backlog

Ideas and follow-ups that are not part of the current phase. Each item names the phase where it
is expected to be picked up.

## Phase 4 (v0.2.0)

- **Energy-saving sleep must be distinguishable from the `sleeping_cell` fault.** The
  energy-saving rApp puts cells to sleep through the simulator action handler. That sleep is an
  intended, announced state, not a fault: a detector trained on the fault labels must not learn
  it as one, and the energy-saving rApp must be scored on it separately. Keep the fault type
  name `sleeping_cell` unchanged (config, `schemas/event-record.schema.json`, labels, dashboard
  colours), and keep its current model: on air at the idle PRB floor, handovers into it fail
  (ASSUMPTIONS C28), its traffic is lost rather than spilled (E3), radio at idle power (P1).
  The energy-saving sleep differs in four ways:
  - **Never in `active_faults`**, and no label on `ran.event.v1`, which stays the
    fault-label stream for ML.
  - **Recorded as an applied action:** the handler publishes each sleep and wake with the
    minute it took effect and the target DNs: a `control_result` record (`applied` or
    `rejected`) on `rapp.action.v1`, stored in `rapp_actions` (decided in the Phase 4 plan).
    `make verify-run` checks that every action is applied once, and that sleeps and wakes pair
    up.
  - **No handover failures into the sleeping cell:** it stops broadcasting, so neighbours have
    no handover target there. Treat it as not eligible, like a cell in outage (C28), not as a
    target that always fails.
  - **Neighbours absorb its load:** use the same headroom rule as outage spillover (E3), with
    pro-rata sharing when several cells ask the same neighbour. The radio is at sleep power,
    as in P1 for an outage.

  Availability (decided in the Phase 4 plan): TS 28.552 5.1.4.1.4 counts the seconds the
  NRCellDU is enabled and unlocked and leaves how those states are set to the implementation.
  The cell stays unlocked and is asleep on purpose, so `CellAvailNRCellDU` stays 100 during
  energy-saving sleep. The vendor counter `VS.EsSleepTime` (seconds asleep in the ROP) is added
  to the NRCellDU record only when it is above 0, so runs without actions stay bit-identical.
  Record both in ASSUMPTIONS.md with the implementation.

  **Acceptance test** (`tests/test_energy_saving_vs_sleeping_cell.py`): same seed, day, cell
  and minute window in three runs, with random faults off. Run A has a scheduled
  `sleeping_cell` fault, run B applies an energy-saving sleep and wake at the same minutes, and
  run C has neither.
  - **Labels:** in A, the fault id is in `active_faults` of the cell's DU and CU records for
    exactly the window, with one start and one end label. In B, no record has anything in
    `active_faults` for the window, there are no `ran.event.v1` labels, and exactly one sleep
    and one wake action are recorded as applied, at the window's first minute and at its end.
  - **Target cell:** 0 active UEs and 0 RRC attempts in both A and B, every minute of the
    window. In A, `RRU.PrbDl` is at the idle floor and the radio at idle power. In B, the cell
    is off air (no PRBs) and the radio at sleep power, so B's `PEE.Energy` < A's < C's.
  - **Neighbours (those that list the cell):**
    - Handover success rate: below C in A. Not below C in B, within a tolerance set from C's
      day-to-day spread; no handover attempts go to the sleeping cell.
    - Load: in A, active UEs and DL PRB equal C (nothing spills). In B they are above C, and
      the absorbed load is at most each neighbour's headroom.
  - **Both edges, minute by minute,** as in `tests/test_fault_edges.py`: the energy-saving
    signature appears exactly in the applied window, including a window that crosses midnight.
  - **No change to existing behaviour:** `tests/test_fault_signatures.py` and the goldens
    still pass, because runs without actions are unchanged.

- **Flaky `schema-compat` job: a stalled 404 body from a freshly started Apicurio.** It has
  failed once in 36 runs on GitHub (run 50127180748, attempt 1, 2026-12-17); the re-run passed.
  - What failed: `test_manifest_versions_register_and_rules_apply`, the first test that writes
    to the registry. Its first call is the existence check
    `GET /groups/gnb-kpi-sim/artifacts/ran.event.v1-value`. The 404 status line and headers
    arrived at once, but reading the 247-byte body hit the client's 15 s socket timeout
    (`Registry.call` reads `e.read()` on every `HTTPError`; `TimeoutError` in
    `http.client._safe_read`). The job's readiness loop had already seen
    `/system/info` answer, so the registry was up.
  - Not reproduced locally: on 4 fresh containers of the same image (ARM64), the first 404 body
    arrived in 0.07–0.16 s, about 10× slower than later 404s (0.01–0.02 s). So the first error
    response of a fresh registry is a cold path. On a 2-vCPU GitHub runner that cold path most
    likely stalled; why the body stalled while the headers did not is not known.
  - Fix:
    - the client ignores the body of a 404 from an existence check;
    - idempotent GETs are retried once on a timeout;
    - the CI readiness loop also waits for one complete 404 round trip, not only
      `/system/info`.

## v0.3.0

Planned as Phase 5 ([phase-prompts.md](phase-prompts.md)), with its steps and success criteria.

- **Handover counters per neighbour relation.** Operators spot a sleeping cell by the
  handovers its neighbours fail *toward it*. Today signal (b) only sees each neighbour's total
  failures (to any target), which dilutes the signal (see the breakdown in
  [rapps.md](rapps.md)). It targets the misses that remain with signal (c): cells whose own
  baseline rate is too low for (c), e.g. 1.64 and 1.98 RRC attempts per minute for the two
  unconfirmed faults with a baseline on p4-90d-s44. TS 28.552 (V18.6.0) defines the counters
  on NRCellRelation:
  - 5.1.1.6.1.7 `MM.HoExeInterReq`, 5.1.1.6.1.8 `MM.HoExeInterSucc` and 5.1.1.6.1.9
    `MM.HoExeInterFail` (subcounters `.UeCtxtRelCmd.cause`, `.RrcReestabReq`,
    `.HoExeSupTimer`, `.RetrUeCtxtReq`): object class "NRCellCU; NRCellRelation";
  - 5.1.1.6.2.1 `MM.HoExeIntraReq` and 5.1.1.6.2.2 `MM.HoExeIntraSucc`: "NRCellCU;
    NRCellRelation" (no intra-gNB failure counter: failures are Req − Succ);
  - preparations `MM.HoPrepInterSucc` and `MM.HoPrepInterFail.cause` (5.1.1.6.1.2–3) too.

  It adds the NRCellRelation managed object (TS 28.541 NRM) to the DN format
  (`pm.dn_format`) and to the PM record schema: a **schema change** (new
  `ran.pm.v1-value` version), so it belongs in v0.3.0, not v0.2.0. The counters must come from
  the config's measurement list (`pm.phase_v1_ran`), and the engine must split each cell's
  handovers over its relations consistently with the per-cell totals.

  Status: the intra-gNB counters are produced since P5.0 a (ASSUMPTIONS.md C31). Inter-gNB
  counters per relation need relations to cells of other gNBs (`neighbours.cross_gnb`, today
  every inter-gNB handover goes outside the scenario): not planned yet.

- **rApp coordination: energy saving avoids the neighbours of a suspected sleeping cell.** Both
  S5 failures of rApp 0.1.0 (dev seed 42, blind seed 43) came from sleeping neighbours that
  concentrated handovers onto an undetected `sleeping_cell` fault ([rapps.md](rapps.md),
  "Development and blind results"). The energy-saving rApp reads the sleeping-cell rApp's
  confirmed alerts from `rapp.action.v1` and does not put to sleep any neighbour of a cell with
  a confirmed alert (and wakes those already asleep), until the alert clears. It must use only
  what a real rApp sees: the alerts, never the fault labels or the simulator's
  `control_result`s (the `in_fault` fix of v0.2.0 already hides unalarmed faults there).
  Evaluate on a fresh blind seed (**46**; the sleeping-cell rApp on **45**), with the `in_fault`
  alarm fix and the criteria in [phase-prompts.md](phase-prompts.md), Phase 5.

- **Interrupted runs are marked as such.** A run whose simulator process ended without a
  `run_completed` / `run_stopped` / `run_failed` record (pod restart, OOMKilled, host reboot)
  stays `running` in `sim_runs` forever (seen with `es-dev` and `es-dev2-replay`, 2026-12-26). On
  startup the simulator service publishes a `run_interrupted` record on `sim.run.v1` for every
  run it left `running` (it knows them from its own state, or from `sim_runs` through the
  consumer side), so `sim_runs` shows status `interrupted`. `make verify-run` fails on it, and
  `drop-run` accepts it as finished.
- **`make drop-run FORCE=1`** for a run stuck at `running` (from before the item above). It
  skips the run-status check only: lag 0 on every ClickHouse consumer group is still required,
  and it still refuses while the simulator is running that run (control API status).
- **Stuck ClickHouse Kafka consumers: root cause, and automatic repair** (P5.0 d). During the
  14-day replay `p5b-mem14` (2026-12-29, dev) `pm_kafka` and `sim_run_kafka` were reported
  `stuck` (pm: 6 partitions, 0 held; lag 883k on one partition) with no broker restart known;
  `make kafka-reattach` repaired them and the run then ingested completely (6,168,960 rows, 0
  errors). Find the cause (ClickHouse and Kafka logs around the rebalance; consumer session and
  poll timeouts under load, the migration 021 `MODIFY QUERY` on `pm_ingest_mv` applied just before
  the run), and make `make wait-ingested` detect a stuck or unassigned consumer and re-attach it
  itself, logging each repair.

## v0.4.0

- **`DRB.MeanActiveUeDl` / `Ul` with the 3GPP meaning; session count as a vendor counter.**
  TS 28.552 5.1.1.23.1 aggregates TS 38.314 4.2.1.3.2: the mean number of UEs with DL data in the
  buffer. The simulator reports users in an active data session (ASSUMPTIONS.md L1, L7, L8),
  10–200 per cell at the busy hour, while its own throughput counters imply about 1 UE with
  buffered data at the busy-hour median (ThpTimeDl / 60 s; ASSUMPTIONS.md "Calibration: Little's
  law"). Listed in the README under known deviations since v0.3.0.
  - Derive `DRB.MeanActiveUeDl/Ul` and `DRB.MaxActiveUe*` from the buffered time, consistent
    with `DRB.UEThp*`.
  - Move the session count to a vendor counter in `vendor_ext` (for example
    `VS.ActiveSessionsDl` / `Ul`); keep the session process (with Little's law) for RRC,
    handovers and night silence.
  - Move the sleeping-cell rApp's signal c (today 0 `DRB.MeanActiveUeDl` and 0
    `RRC.ConnEstabAtt`) to the vendor session counter or `RRC.ConnMean`, and re-tune its
    thresholds and scores (docs/rapps.md).
  - Update the fault signature table (docs/faults.md), goldens, dashboards and the data API's
    counter lists.

## Phase 7

- **OAuth2 for the data API.** In dev the data API has no authentication (the README says so).
  O-RAN R1 uses OAuth2 client credentials; add it with the R1 adapter or the hardening work,
  with tokens issued in-cluster and no secrets in the repo.

- **Consider a time-sorted projection on `pm_1m` for cross-cell time-range queries at larger
  scale.** `pm_1m` is sorted cell-first (`run_id, meas_obj_class, meas_obj_ldn, begin_time`),
  which suits per-cell time series. A query over all cells for a time window instead relies on
  the minmax index on `begin_time` and the 512-row granules. It reads about one boundary
  granule per cell plus the window's own granules: about 0.71M rows for 1 day and 150 cells,
  for 432,000 rows in the window. That cost grows with the number of cells. A projection
  sorted by `(run_id, begin_time, ...)` would make such reads proportional to the window.
  Check before adopting:
  - how projections behave with ReplacingMergeTree and FINAL
    (`deduplicate_merge_projection_mode`);
  - the extra storage;
  - the effect on merge cost.

- **Materialized columns (or Map subcolumns) for the counters the KPI views use.** The maps
  `counters`, `dists` and `vendor_ext` are read whole. With the Phase 3 records the 1-day
  150-cell `kpi_15m` query reads about 300 MiB for the same ~0.6–0.7M rows (Phase 2: 95 MiB);
  `high_load_ratio` alone adds the `dists` map. Generate (from the config, like 006/007) one
  MATERIALIZED column per KPI input on `pm_1m` and point the views at it, or use Map
  subcolumns / a bucketed Map serialization if the ClickHouse version can read one key without
  the rest. Measure bytes read before and after on the 90-day run.

## Simulator model (phase to be decided)

- **Build records as columns (NumPy / Arrow) instead of dicts.** About 70% of the time per
  simulated day (≈3.5 s of 5 s) goes into creating one dict per record. Column batches would
  feed Kafka and ClickHouse writers directly and cut the 90-day run time.

- **DL PDCP packet drops at the CU-UP.** Under a transport bottleneck the PDCP delay is clipped
  at rho = 0.95 (flat 20 ms, ASSUMPTIONS.md U1); a real CU-UP also discards packets there. Add
  the DL PDCP drop measurement of TS 28.552 (exact name and clause to verify in the spec before
  use) on GNBCUUPFunction, driven by the queue load above the limit.
- **One engine entry point.** `Engine.day` (cells only) and `Engine.day_with_gnbs` (cells and
  gNBs) exist side by side. Replace both with one call that returns a single result with cells
  and gNBs (as `SimDay` does), and update the tests that use `Engine.day` directly.

- **Per-cell radio power counter.** `PEE` records are per gNB, so energy saving shows as the
  gNB's energy falling, not per cell (Phase 4 decision). A vendor counter on NRCellDU (for
  example `VS.RuAvgPower`, mean radio-unit input power of the cell over the ROP, from the same
  per-second model as P1) would show it per cell. It changes every NRCellDU record: new goldens,
  a new pm schema version and a CHANGELOG entry.

## Developer tooling (phase to be decided)

- **Preload images into kind from the local Docker cache.** `make e2e` spends about 12 of its
  17–22 minutes in `make up-dev`, mostly pulling the same pinned images (Strimzi, Kafka,
  Apicurio, Redis, ClickHouse, Grafana) into a fresh cluster. Pull them once on the host
  (`docker pull`, tags from `deploy/versions.env`) and `kind load docker-image` them right after
  `kind create cluster`; the image list must come from `versions.env` and the rendered charts so
  it cannot drift. Measure the e2e time before and after.

- **ClickHouse Kafka consumers can lose their partition assignment.** After a short broker
  outage (2026-12-16, during the `p4-90d` run) the `sim_run_kafka` consumer kept polling with no
  partition assigned. Detection (`kafka-consumers.sh`: wait-ingested, verify-run and
  pipeline-check name the stuck group) and the manual repair (`make kafka-reattach`) are done.
  Still open: repair it automatically, or avoid it with `kafka_num_consumers` or librdkafka
  reconnect settings.
