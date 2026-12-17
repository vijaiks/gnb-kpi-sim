# gnb-kpi-sim

Synthetic 5G NR RAN performance data for developing and testing rApps and forecasting models.
A statistical simulator turns a 24-hour, persona-based traffic model into 3GPP TS 28.552
performance measurement (PM) counters for 150 NR cells, injects labelled faults, and streams the
records through Kafka into ClickHouse, where TS 28.554 KPIs are computed as SQL views. The whole
platform runs on a local Kubernetes cluster (kind or k3s), and every run is bit-for-bit
reproducible from its seed and config.

> **Disclaimers.** All data produced by this project is **synthetic**: it comes from a
> statistical model, not from a real network or real subscribers, and is not a benchmark of
> any vendor's equipment. This project is **not affiliated with or endorsed by 3GPP, ETSI or
> the O-RAN Alliance**; their names are used only to say which specifications the data follows.

## What you get

- **Simulator:** 3 gNBs × 50 cells (n78 TDD 100 MHz and n28 FDD 20 MHz carriers), five traffic
  personas (business, residential, transport hub, stadium, rural), 1-minute ROPs.
  306 PM records per minute: NRCellDU and NRCellCU per cell, GNBCUUPFunction and PEE per gNB,
  with 52 TS 28.552 counters (plus `VS.` vendor counters).
- **Faults and events:** random and scheduled faults (cell outage, sleeping cell, interference,
  gradual degradation, transport bottleneck), a stadium match and outage spillover. Fault
  labels go to their own Kafka topic (`ran.event.v1`), and every PM record lists the faults
  active on it, so the data can be used to train and score anomaly detectors.
- **Pipeline:** Kafka (Strimzi, KRaft) with an Apicurio schema registry → ClickHouse
  (`pm_1m`, 15-minute and 1-hour rollups, 16 KPIs per cell and per gNB: 10 from TS 28.554
  and 6 operator KPIs such as BLER and PRB utilisation).
- **Dashboards:** Grafana, including "Faults over KPIs" (KPIs with fault periods shaded).
- **Checks:** `make verify-run` proves a run arrived complete (row counts, no duplicates,
  labels consistent with records); `make e2e` does it from an empty machine.

## Architecture

```mermaid
flowchart LR
    cfg["config/scenario-1.v2.json<br/>topology, personas, faults"] --> sim
    subgraph k8s["Kubernetes (kind / k3s)"]
        sim["Simulator<br/>traffic model → TS 28.552 counters<br/>control API"]
        reg["Apicurio<br/>schema registry"]
        kafka[("Kafka<br/>ran.pm.v1 · ran.event.v1<br/>ran.topology.v1 · sim.run.v1")]
        ch[("ClickHouse<br/>pm_1m → pm_15m / pm_1h<br/>TS 28.554 KPI views")]
        redis[("Redis<br/>latest record per cell")]
        graf["Grafana"]
        sim -- "PM records, fault labels" --> kafka
        sim -. "schema ids" .- reg
        sim -- "realtime mode" --> redis
        kafka --> ch
        ch --> graf
    end
    ch --> consumers["rApps, ML models<br/>(roadmap)"]
    kafka --> consumers
```

The simulator only produces data. Consumers read it from Kafka topics or ClickHouse and never
call into the simulator, except through its control API (start, stop, speed, seed).

## Screenshots

"Faults over KPIs" dashboard. Outage on cell gnb1003-c023 (red; the cell's KPIs are NULL while
it is out of service):

![Faults over KPIs: cell outage](docs/images/faults-over-kpis-outage.png)

Transport bottleneck on gNB 1001 (blue; the CU-UP PDCP delay hits its 20 ms limit):

![Faults over KPIs: transport bottleneck](docs/images/faults-over-kpis-transport.png)

## Requirements

- **Machine:** 16 GB RAM. The cluster alone uses about 7–8 GiB (dev or `make e2e`, measured);
  run one cluster at a time (`make e2e` refuses while dev runs unless `STOP_DEV=1`).
- **Disk:** about 15 GiB free for one cluster (container images, Kafka, ClickHouse), plus the
  data of long runs (a 90-day run is about 7 GiB in ClickHouse).
- **Time:** 20–25 min for a first `make e2e` (most of it pulling images); later runs reuse
  nothing from the throwaway cluster, so they take about as long.
- Docker, kind, kubectl, helm, uv; tested with kind v0.33.0 on Docker Desktop (WSL2), 12 CPUs.

## Quick start

You need Docker, [kind](https://kind.sigs.k8s.io/), kubectl, helm and
[uv](https://docs.astral.sh/uv/) (uv installs Python 3.11 itself if needed).

**No cluster: generate a day of data to Parquet (about 4 minutes)**

```bash
make install       # uv sync --locked
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id demo \
    --output parquet --out out/
```

**Whole platform, from zero to a verified 7-day run (20–25 minutes)**

```bash
make e2e           # throwaway kind cluster kind-e2e: deploy, 7-day run, verify-run, then delete
```

**A dev cluster to keep and explore**

```bash
kind create cluster --name dev --config deploy/kind/e2e.yaml \
    --image "$(sed -n 's/^KIND_NODE_IMAGE=//p' deploy/versions.env)"   # context kind-dev
make up-dev        # Kafka, Apicurio, Redis, ClickHouse (ns data); Grafana (ns obs)
make migrate register-schemas sim-up
make sim-ctl ARGS="start --run-id demo --mode backfill --speed max --days 7"
make verify-run RUN_ID=demo
make grafana-port-forward   # http://localhost:3000, dashboard "Faults over KPIs"
make down          # remove everything up-dev created (then: kind delete cluster --name dev)
```

The [command reference](#command-reference) below lists every target.

## Reproducibility

A run is reproducible from **the same seed, the same config and the same `uv.lock`**. The
random draws come from numpy, and numpy releases can change how a distribution is sampled, so
the same seed gives other values on another numpy version. `pyproject.toml` therefore keeps
numpy below 2.5 (`numpy>=2.4.6,<2.5`), and `uv.lock` resolves one version for every Python. The
`run_started` event on `sim.run.v1` records the versions used (`runtime.python`,
`runtime.numpy`).

The same seed, config and `uv.lock` give bit-identical output on all CPUs tested in CI (x86_64
with/without AVX-512, ARM64); run `python -m sim.tools.fp_probe` to check yours. The golden
checksum (`tests/golden/scn1-1d.json`) was generated on ARM64 and the CI job `golden` reproduces
it on x86_64 runners. numpy chooses SIMD versions of `exp` and `log`
per CPU, and its AVX-512 versions are not bit-identical to the others, so the `sim` package turns
them off when it is imported (`NPY_DISABLE_CPU_FEATURES`, x86_64 only) and refuses to generate
data if numpy was imported first. `python -m sim.tools.fp_probe` shows a machine's CPU, numpy's
SIMD features and whether its `exp`/`log1p`/`log10`/`sqrt` match the reference bit for bit.

Moving to numpy 2.5 is a deliberate change: in the same PR, regenerate the goldens
(`tests/data/phase2_checksums.json`, `make golden-update`) and add a CHANGELOG note that runs
made before it are not reproducible on the new version.

## 3GPP scope and known deviations

- **Measurements:** 3GPP TS 28.552 V18.6.0 names, exactly as listed in
  `config/scenario-1.v2.json` (`pm.phase_v1_ran`). Values the spec does not define go in
  `vendor_ext` with a `VS.` prefix (for example `VS.ThpVolDl`, the volume term of the
  throughput formula, so rollups can compute throughput exactly).
- **KPIs:** TS 28.554 (V20.3.0 for the formulas cited in `sim/engine/ASSUMPTIONS.md`),
  computed in ClickHouse views; `kpi_catalog` lists each KPI with its clause and formula.
  Six operator KPIs (BLER, RRC setup success rate, PRB utilisation) are built from TS 28.552
  counters and marked as such.
- **Records:** one JSON record per managed object and ROP, with a 3GPP-style DN
  (`ManagedElement=…,GNBDUFunction=…,NRCellDU=…`), validated against
  `schemas/pm-record.schema.json`. This is not the TS 32.432 XML file format.

Known deviations (details and reasons in
[`sim/engine/ASSUMPTIONS.md`](sim/engine/ASSUMPTIONS.md), "Not modelled"):

- The engine is statistical (per-minute averages); there is no slot-level scheduler.
- Only the totals of sub-counters (per QoS, S-NSSAI, cause, MCS index `.X`) are reported,
  under the base name.
- Some counters are not produced: `DRB.PdcpF1Delay` (taken as 0 in the integrated DL delay
  KPI), `DRB.RlcSduLatencyDl`, and the F1-U / Xn-U / X2-U volumes of the split-gNB energy
  efficiency form. PDCP packet drops are not modelled.
- Active UEs come from the traffic model only (they do not grow when a fault slows a cell), and
  UL load does not change radio-unit power.
- 5G Core counters are not implemented.

## Roadmap

| Version | Content |
|---|---|
| 0.1.0 (this release) | Simulator, faults and labels, Kafka → ClickHouse pipeline, KPIs, dashboards, `make e2e` |
| 0.2.0 | rApp interface: a DME-like data API, an energy-saving rApp that puts cells to sleep through the simulator, an anomaly rApp scored against the fault labels |
| later | Forecasting (dataset builder, models tracked in MLflow, a forecast topic); observability and hardening (Prometheus, Loki, Tempo, alerts, an umbrella chart) |

## Command reference

```bash
# Requires uv (https://docs.astral.sh/uv/); it installs Python 3.11 itself if needed
make install       # uv sync --locked
make lint test     # uv run ruff / uv run pytest

# Dev cluster (kubectl context must be kind-dev); pinned versions: deploy/versions.env
make up-dev        # Strimzi+Kafka, Apicurio, Redis, ClickHouse in ns "data"; Grafana in ns "obs"
make migrate       # apply clickhouse/migrations (re-runnable)
make verify-dev    # Grafana queries the ClickHouse smoke_test table
make grafana-port-forward   # http://localhost:3000
make down          # remove all releases, Strimzi CRDs and namespaces

# Simulator (Phase 1)
make backfill-dev DAYS=7 RUN_ID=scn1-dev   # build + kind-load image, run the backfill Job (ns sim)
make pm-check RUN_ID=scn1-dev              # rows, completeness, checksum, config hash (sim_runs)
make backfill-local DAYS=1 RUN_ID=local    # same, but run on this machine via port-forward
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id t --output none
uv run python -m sim.calibrate --config config/scenario-1.v2.json --days 5   # busy-hour PRB spread
make dashboards                            # re-ship dashboards/grafana/*.json to Grafana

# Phase 2: Kafka pipeline (sim -> ran.pm.v1 -> ClickHouse pm_1m -> pm_15m/pm_1h -> kpi_15m/kpi_1h)
make sim-up                                # build, load and deploy the simulator service + control API (ns sim)
make sim-ctl ARGS="start --run-id scn1-90d --mode backfill --speed max --days 90"
make sim-ctl ARGS="start --run-id live --mode realtime"   # 1 ROP per minute; latest record per DN in Redis
make sim-ctl ARGS="speed 1440"             # accelerated mode only
make sim-ctl ARGS="status"                 # or stop | seed N | run_id X | wait --timeout 3600
make pipeline-check RUN_ID=scn1-90d        # rows, FINAL, unique keys, sim_runs, pm_kafka_errors, lag, disk
make verify-run RUN_ID=scn1-90d            # PASS/FAIL (exit 1): status, FINAL = delivered, no dups, grid, lag 0, no errors
make backfill-dev DAYS=1 RUN_ID=x OUTPUT=kafka   # one-shot Job instead of the service
make replay-errors                         # re-ingest ran.pm.v1 rows from pm_kafka_errors (see below)
make register-schemas                      # schemas/registry.json versions in Apicurio, BACKWARD on (strict)
make schema-check                          # schema changes vs main (BASE=ref) in a throwaway Apicurio
make gen-sql                               # regenerate migrations 006/007 from the config (re-applied by migrate when changed)
make test-integration                      # pytest -m clickhouse against the dev ClickHouse (db gnb_it)

# Phase 3: faults, labels, gNB records, all KPIs
make verify-run RUN_ID=x                   # also: every fault has start + end labels, active_faults = labels
make drop-run RUN_ID=x TIMEOUT=120         # waits for the run end + lag 0 on all ClickHouse groups, else refuses
make kafka-consumers                       # lag and partitions per ClickHouse consumer group (ok, stuck, ...)
make kafka-reattach                        # repair consumers that lost their partitions (see Troubleshooting)
uv run python dashboards/gen_faults_over_kpis.py   # regenerate the Faults over KPIs dashboard JSON

# End-to-end and golden checks
make e2e STOP_DEV=1     # fresh kind cluster kind-e2e -> 7-day run -> verify-run -> down (17-22 min)
make golden-check       # no cluster: 1-day Parquet run vs tests/golden/scn1-1d.json (about 4 min)
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id x --output parquet --out out/

# Simulator image (no registry: loaded straight into the kind cluster "dev")
make docker-build  # gnb-kpi-sim:dev
make kind-load     # kind load docker-image gnb-kpi-sim:dev --name dev
```

### Faults and scenario events

Faults are configured under `faults` in `config/scenario-1.v2.json`:

- **Random faults:** a rate per cell (or per gNB) per day for each type: `cell_outage`,
  `sleeping_cell`, `interference_spike`, `gradual_degradation` and `transport_bottleneck`.
- **Scheduled faults:** `faults.scheduled[]`, with a local start time and a duration. Scenario 1
  has `f-001`, an outage of gnb1002-c017 on 2026-01-15 at 02:00 for 90 min, and `f-002`, a
  transport bottleneck on gNB 1001 on 2026-01-22 at 08:00 for 60 min.

Random faults are drawn from the seed per day and target, so the same seed and config give the
same faults in backfill, accelerated and realtime runs. Scenario events are configured under
`events`:

- **Stadium match:** Saturdays 18:00–22:00 on the stadium cells, 6× load with 45-minute ramps.
- **Outage spillover:** neighbours absorb up to 70 % of an outage cell's load.

Each fault and event gets one start and one end label on `ran.event.v1`
(`schemas/event-record.schema.json`, key `fault_id`). A fault still running when the run stops
gets `truncated: true` and the real stop time. Each PM record's `active_faults` lists the faults
whose labels cover it, so the labels and the records can be checked against each other
(`fault_label_mismatch`, `make verify-run`). Scenario events are context only and never appear
in `active_faults`.

The model of each fault and event (what changes, in which order, and which records are labelled)
is in ASSUMPTIONS F1–F7 and E1–E4.

### End-to-end check (`make e2e`)

`make e2e` proves the platform from zero in one command: it creates a throwaway kind cluster
(`kind-e2e`, `deploy/kind/e2e.yaml`, node image pinned in `deploy/versions.env`), runs
`make up-dev`, `migrate`, `register-schemas` and `sim-up`, a 7-day accelerated run, waits until
ClickHouse has ingested everything, checks the row count against the config
(306 × 10,080 = 3,084,480) and `make verify-run` (including the label checks), then
`make down` and deletes the cluster. It prints the time of each step and the total, and exits
non-zero on any failure. Cleanup runs from an `EXIT` trap, so a failed step, Ctrl-C or a
kill all end the same way: `make down`, `kind-e2e` deleted, the dev cluster started again (with
`STOP_DEV=1`) and waited for until its pods are ready. `KEEP=1` keeps a failed cluster for
debugging; `E2E_FAIL_AT="make migrate"` fails that step on purpose to test the cleanup.

It never touches the dev cluster silently: while `kind-dev` runs, e2e refuses unless
`STOP_DEV=1`, which stops dev's node containers for the run and starts them again at the end
(their data is kept). It also refuses with less than 10 GiB free (`E2E_MIN_FREE_GIB`).

Resources measured over four `make e2e` runs (kind v0.33.0, 3 nodes, 12 CPUs, Docker Desktop on WSL2):

| | Peak |
|---|---|
| RAM, the three kind node containers | 7.0–7.7 GiB (plan for 8 GiB free) |
| Disk, node `/var` (container images, PVs, logs) | 12.4–13.4 GiB (plan for 15 GiB) |
| of which ClickHouse `pm_1m` (7 days, compressed) | 0.54 GiB |
| of which Kafka log directory | 2.0 GiB |
| Total time | 17–22 min: `make up-dev` (image pulls) about 12 min, the 7-day run 2–3 min; plan for 20–25 min |

The light CI job `golden` needs no cluster: a 1-day run to Parquet (`--output parquet --out DIR`:
`pm.parquet` with the `pm_1m` columns, `events.parquet`, `run.json`), every record validated
against the JSON schema, the files read back with the expected Arrow schemas and row count, and a
checksum of the canonical records (sorted by `meas_obj_ldn`, `begin_time`; sorted-key JSON;
floats as `.17g`; the label wall-clock field `published_at` left out) compared with
`tests/golden/scn1-1d.json`. After an intended model change, or a numpy minor-version change,
run `make golden-update` and commit the golden in the same PR.

### Dead-letter table and replay

`pm_1m` is fed by a ClickHouse Kafka engine table with `kafka_handle_error_mode = 'stream'`: a message
that cannot be read lands in `pm_kafka_errors` (with topic, partition, offset, error and the raw
payload) instead of stopping the consumer. This also applies to transient errors: if a block fails
with `MEMORY_LIMIT_EXCEEDED`, its valid messages go to `pm_kafka_errors` and their offsets are
committed. `make pipeline-check` reports the error count; `make replay-errors` re-ingests the
`ran.pm.v1` rows (duplicates collapse in `pm_1m`, a ReplacingMergeTree) and removes them from the
table. Messages that really are malformed fail again and stay listed.
`default.pm_kafka_error_counts` splits the errors per run into `parse_errors` (bad data) and
`server_errors` (memory limit, timeout: the message may be fine). `make verify-run` fails when the
run has any error rows; `make replay-errors` re-ingests only the server-class ones.

### Troubleshooting

**A run never finishes ingesting after a Kafka broker restart.**

- **Symptoms.** `make verify-run`, `make drop-run` (wait-ingested) or `make e2e` report a
  consumer group as `stuck` or `unassigned`, for example:

      consumer group clickhouse-sim-run is stuck: lag 1, ClickHouse table sim_run_kafka holds 0 of 1 partitions (repair: make kafka-reattach)

  Other signs: `sim_runs` shows the run as `running` long after the simulator finished, or
  `pm_1m` stops growing.
- **Cause.** After a broker restart, a ClickHouse Kafka engine consumer can keep polling with
  no partition assigned. Its lag never falls, so waiting does not help.
- **Check.** `make kafka-consumers` shows lag, the topic's partitions and the partitions
  ClickHouse holds for each group.
- **Repair.** Run `make kafka-reattach`. It re-attaches (`DETACH TABLE` / `ATTACH TABLE`) only
  the Kafka tables that are `stuck` or `unassigned`, waits until every partition is assigned
  again, and is a no-op when nothing is wrong. To force particular tables, set
  `TABLES="pm_kafka sim_run_kafka ran_event_kafka"`.
- **After the repair.** Consumption resumes from the committed offsets. A block that was
  written but not committed is read again, and FINAL removes the copies (`pm_1m`, `sim_runs`
  and `ran_events` are ReplacingMergeTree). Then run `make verify-run RUN_ID=...` again.

### What protects what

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

### Querying rollups and KPIs

`pm_15m`, `pm_1h`, `kpi_15m`, `kpi_1h` (per cell), `kpi_cell_15m`, `kpi_cell_1h` (one cell),
`kpi_gnb_15m` and `kpi_gnb_1h` (per gNB) are parameterized views; the run and time filters are applied to `pm_1m` itself (partition `run_id`,
minmax index on `begin_time`, 512-row granules). `kpi_catalog` lists every KPI with its TS 28.554
clause, formula, unit and level.

```sql
SELECT * FROM default.kpi_15m(run_id = 'scn1-90d', from = '2026-02-01 08:00:00', to = '2026-02-02 08:00:00');
```

`from` is inclusive and `to` exclusive, on `begin_time` (UTC). On the 90-day run this query (150
cells, 1 day, 14,400 rows) reads about 0.71M of 38.9M rows in about 0.1 s.

For one cell use `kpi_cell_*` with the DNs of its NRCellDU and NRCellCU: the filter is on the
`pm_1m` sort key, so a 1-day query reads 5,120 rows instead of 709,632 (`kpi_15m ... WHERE
cell_id = ...` cannot skip the other cells):

```sql
SELECT * FROM default.kpi_cell_15m(run_id = 'r', from = '2026-02-01 08:00:00', to = '2026-02-02 08:00:00',
    du_ldn = 'ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU=17',
    cu_ldn = 'ManagedElement=gnb1001,GNBCUCPFunction=1,NRCellCU=17');
```

Fault labels and scenario events (`ran.event.v1`) land in `ran_events`. `fault_periods` gives one
row per fault or event with its start, planned end, real end and `truncated` flag;
`fault_label_mismatch` lists every record and ROP where `active_faults` and the labels disagree
(empty for a good run; `make verify-run` checks it):

```sql
SELECT fault_id, type, start_time, end_time, truncated, target_dns
FROM default.fault_periods(run_id = 'r', from = '2026-01-05 00:00:00', to = '2026-01-06 00:00:00');
SELECT problem, count() FROM default.fault_label_mismatch(run_id = 'r') GROUP BY problem;
```

### Dashboards

- **gNB PM overview** (`dashboards/grafana/pm-overview.json`): PRB profile per persona.
- **Faults over KPIs** (`dashboards/grafana/faults-over-kpis.json`): pick Run → gNB → Cell (each
  list filtered by the one before) and a rollup (15m / 1h). Panels query `kpi_*`, `kpi_gnb_*`
  and `pm_*` with the dashboard's time range, widened to whole buckets. Faults from
  `fault_periods` are shaded as region annotations, one colour per type (outage red, sleeping
  purple, interference orange, transport blue, degradation yellow, scenario events green),
  for the selected cell or the whole gNB ("Fault shading"). The fault table shows
  `label_status` and lists anything not `ok` first, in red; two stats show the
  `active_faults` vs labels mismatches of the run and the labels not ok in range. Grafana
  cannot take a dashboard's default time range from a variable, so the **Run span** link sets
  the range to the selected run (start to last ROP). Cell panels read `kpi_cell_*`. The JSON is
  generated by `dashboards/gen_faults_over_kpis.py` (a test fails if it is stale).

Screenshots of this dashboard are at the top of this README.

## Development

History imported from the private development repo; PR numbers refer to it.

The project was built phase by phase with an AI coding assistant (Claude Code):
`CLAUDE.md` holds the project rules it follows, and `docs/phase-prompts.md` the prompt for
each phase. `docs/backlog.md` lists known follow-ups. See [CONTRIBUTING.md](CONTRIBUTING.md)
for how to contribute and [CHANGELOG.md](CHANGELOG.md) for changes.

## Author

Vijai Kumar ([@vijaiks](https://github.com/vijaiks)). I write about this project and related
work on my blog: [vijaik.hashnode.dev](https://vijaik.hashnode.dev).

If you use the software or its data, please cite it ([CITATION.cff](CITATION.cff)).

## License

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Security issues: see
[SECURITY.md](SECURITY.md).
