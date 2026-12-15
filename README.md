# gnb-kpi-sim

5G NR gNB KPI simulator platform: 24-hour traffic model -> 3GPP TS 28.552 counters -> Kafka -> ClickHouse (TS 28.554 KPIs) -> rApps and forecasting models, on a local k3s cluster.

- Project rules for Claude Code: `CLAUDE.md`
- Phase-by-phase prompts: `docs/phase-prompts.md`
- Scenario 1 (3 gNBs x 50 cells): `config/scenario-1.v2.json`
- PM record contract: `schemas/pm-record.schema.json`

Status: Phase 1 (simulator MVP): 150 cells, NRCellDU + NRCellCU records at 1-minute
granularity, backfill into ClickHouse `pm_1m`, Grafana PRB dashboard. Modelling assumptions:
[`sim/engine/ASSUMPTIONS.md`](sim/engine/ASSUMPTIONS.md).

## Quickstart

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

# Simulator image (no registry: loaded straight into the kind cluster "dev")
make docker-build  # gnb-kpi-sim:dev
make kind-load     # kind load docker-image gnb-kpi-sim:dev --name dev
```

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

Outage on cell gnb1003-c023 (red; the cell's KPIs are NULL while it is out of service):

![Faults over KPIs: cell outage](docs/images/faults-over-kpis-outage.png)

Transport bottleneck on gNB 1001 (blue; the CU-UP PDCP delay hits its 20 ms limit):

![Faults over KPIs: transport bottleneck](docs/images/faults-over-kpis-transport.png)
