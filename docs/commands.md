# Command reference

Every `make` target, grouped by job. `make help` prints the same list from the Makefile. Cluster
targets act on the kubectl context `kind-dev` and refuse any other (`EXPECTED_CONTEXT`); pinned
versions are in [`deploy/versions.env`](../deploy/versions.env) (`make versions` prints them).
Run ids below (`demo-7d`, `demo-90d`) are examples.

## Python environment and tests

```bash
make install            # uv sync --locked: .venv with exactly what uv.lock pins
make lock               # re-resolve after editing pyproject.toml (commit pyproject.toml + uv.lock)
make lint               # ruff check + format check
make format             # apply ruff fixes and formatting
make test               # fast suite (tests marked slow skipped), 4 workers: about 2 min
make test-slow          # only the slow tests (full-day and multi-day runs): about 5 min
make test-all           # everything
make test-integration   # tests/integration against the kind-dev ClickHouse (throwaway db gnb_it)
make golden-check       # no cluster: 1-day Parquet run vs tests/golden/scn1-1d.json (about 4 min)
make golden-update      # rewrite the golden after an intended model change (same PR)
uv run python -m sim.tools.fp_probe   # does this CPU reproduce the reference floating-point results?
```

## Cluster lifecycle

```bash
make cluster-dev         # kind cluster dev (deploy/kind/dev.yaml, pinned node image); no-op if it exists
make up-dev             # Strimzi + Kafka, Apicurio, Redis, ClickHouse (ns data); Grafana (ns obs); idempotent
make migrate            # apply clickhouse/migrations/*.sql; applied files are skipped (re-runnable)
make materialize-kpi-columns   # store the KPI input columns in runs written before the migration (RUN_ID optional; re-runnable)
make register-schemas   # schema versions of schemas/registry.json in Apicurio, BACKWARD rule on (re-runnable)
make verify-dev         # prove Grafana can query ClickHouse (read-only)
make template           # render all releases locally, no cluster changes
make down               # remove all releases, Strimzi CRDs and the sim, obs and data namespaces
kind delete cluster --name dev

make e2e STOP_DEV=1     # from zero on a throwaway cluster kind-e2e: deploy, 7-day run, verify-run, data API, closed loop, delete
make e2e STOP_DEV=1 CHAOS=1  # the same plus a broker freeze + kill during a run and a killed simulator (before each release)
                        # (KEEP=1 keeps a failed cluster, E2E_DAYS=N); details in docs/e2e.md
```

## Simulator service and runs

```bash
make sim-up             # build, kind-load and (re)deploy the simulator service + control API (ns sim)
make sim-ctl ARGS="start --run-id demo-7d --mode backfill --speed max --days 7"
make sim-ctl ARGS="start --run-id demo-90d --mode accelerated --speed max --days 90"
make sim-ctl ARGS="start --run-id live --mode realtime"   # 1 ROP per minute; latest record per DN in Redis
make sim-ctl ARGS="speed 1440"     # accelerated mode only
make sim-ctl ARGS="status"         # or: stop | seed N | run_id X | wait --timeout 3600
make docker-build       # build the simulator image gnb-kpi-sim:dev (sim-up does this)
make kind-load          # load it into the kind cluster "dev" (no registry)
```

One-shot runs without the service:

```bash
make backfill-dev DAYS=7 RUN_ID=demo-7d             # in-cluster Job, written to ClickHouse
make backfill-dev DAYS=1 RUN_ID=demo-1d OUTPUT=kafka   # in-cluster Job through Kafka
make backfill-local DAYS=1 RUN_ID=local             # on this machine via port-forward
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id demo \
    --output parquet --out out/                     # no cluster: Parquet files
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id t --output none
```

## Data API (rApps)

```bash
make data-api-up            # build, kind-load and (re)deploy the data API (ns data, read-only ClickHouse user)
make data-api-port-forward  # http://localhost:8080 (/docs: OpenAPI UI; no auth in dev)
make data-api-openapi       # regenerate data_api/openapi.json after an API change (CI checks it)
```

```bash
make rapp-sleeping-cell RUN_ID=p4-90d                  # sleeping-cell rApp replay Job; alerts to rapp.action.v1
make rapp-sleeping-cell RUN_ID=p4-90d RAPP_OUTPUT=jsonl   # alerts in the Job log only
make fault-counts RUNS="45:90 46:14"                    # fault counts per type from the seeded schedule (SEED:DAYS), before a run exists
make score-rapp RUN_ID=p4-90d LABEL=development       # score the rApp's alerts against the labels (JSON=1 adds JSON)
make rapp-actions-drop RUN_ID=p4-90d RAPP=sleeping-cell  # delete one rApp's actions of a run (replay of the same version)
make score-rapp RUN_ID=p4-90d RAPP_VERSION=0.2.1       # pick one rApp version when a run has several
make action-log RUN_ID=es-dev                           # save a run's control results to results/action-logs/RUN_ID.jsonl
make sim-replay RUN_ID=es-dev-replay LOG=results/action-logs/es-dev.jsonl DAYS=14 SEED=42  # replay them (bit-identical PM)
make rapp-energy-saving RUN_ID=es-dev                   # energy-saving rApp Job: follows a paced run live
make score-es RUN_ID=es-dev BASELINE=p4-90d             # energy-saving criteria S1-S5 against the same seed without the rApp
make topology-republish RUN_ID=p4-90d                # publish an older run's topology again (adds timezone)
```

See [data-api.md](data-api.md) and [rapps.md](rapps.md).

## Checking and cleaning up runs

```bash
make verify-run RUN_ID=demo-7d       # PASS/FAIL: status, FINAL = delivered, no duplicates, grid,
                                     # lag 0, no errors, every fault labelled, active_faults = labels;
                                     # lists consumer re-attaches; fails an interrupted run
make pipeline-check RUN_ID=demo-7d   # rows, FINAL, unique keys, sim_runs, errors, lag, disk (OPTIMIZE=1)
make pm-check RUN_ID=demo-7d         # rows, completeness, checksum and sim_runs entry of a run
make drop-run RUN_ID=demo-7d TIMEOUT=120   # delete a run; waits for its end and lag 0, else refuses
make drop-run RUN_ID=old FORCE=1     # a run left `running` with no final record: skips the status
                                     # check only (lag 0 still; refuses while the sim runs it)
make wait-ingested RUN_ID=demo-7d    # run finished and lag 0 on every ClickHouse group (TIMEOUT, default 900 s);
                                     # re-attaches a consumer stuck for 30 s, recorded (REATTACH=0: off)
make kafka-consumers                 # lag and partitions per ClickHouse consumer group
make kafka-reattach                  # repair consumers that lost their partitions (docs/operations.md);
                                     # recorded in ingest_repairs (for RUN_ID if given)
make replay-errors                   # re-ingest server-class errors from pm_kafka_errors
```

## Schemas and generated SQL

```bash
make schema-check       # schema compatibility vs BASE (default main) in a throwaway Apicurio
make gen-sql            # regenerate migrations 006/007 (rollups, relation views, KPI columns and views) from the config
```

## Dashboards and port-forwards

```bash
make grafana-port-forward   # http://localhost:3000 (prints how to read the admin password)
make ch-port-forward        # ClickHouse HTTP on localhost:8123
make dashboards             # ship dashboards/grafana/*.json to Grafana (picked up within ~1 min)
uv run python dashboards/gen_faults_over_kpis.py   # regenerate the Faults over KPIs dashboard JSON
```

## Calibration tools

```bash
uv run python -m sim.calibrate --config config/scenario-1.v2.json --days 5   # busy-hour PRB spread
uv run python -m sim.tools.calibrate_night_floor   # night silent streaks per persona (current config)
```
