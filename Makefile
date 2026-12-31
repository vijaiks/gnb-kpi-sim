# gnb-kpi-sim developer targets. Pinned versions live in deploy/versions.env.
include deploy/versions.env

SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c

EXPECTED_CONTEXT ?= kind-dev
CH_NS            ?= data
OBS_NS           ?= obs
SIM_NS           ?= sim
KIND_CLUSTER     ?= dev
SIM_IMAGE_REPO   ?= gnb-kpi-sim
SIM_IMAGE_TAG    ?= dev
SIM_IMAGE        := $(SIM_IMAGE_REPO):$(SIM_IMAGE_TAG)
CH_RELEASE       := clickhouse
GRAFANA_RELEASE  := grafana
STRIMZI_RELEASE  := strimzi
KAFKA_RELEASE    := kafka
APICURIO_RELEASE := apicurio
REDIS_RELEASE    := redis
SIM_RELEASE      := sim
DATA_API_RELEASE := data-api
OUTPUT           ?= kafka
ARGS             ?= status
UV               ?= uv
DAYS             ?= 7
RUN_ID           ?= scn1-dev
VALIDATE         ?= sample

KUBECTL := kubectl --context $(EXPECTED_CONTEXT)
HELM    := helm --kube-context $(EXPECTED_CONTEXT)

CH_ARGS := $(CH_RELEASE) deploy/helm/clickhouse \
	--namespace $(CH_NS) \
	-f deploy/helm/clickhouse/values-dev.yaml \
	--set image.repository=$(CLICKHOUSE_IMAGE) \
	--set image.tag=$(CLICKHOUSE_IMAGE_TAG)

GRAFANA_ARGS := $(GRAFANA_RELEASE) $(GRAFANA_CHART) \
	--version $(GRAFANA_CHART_VERSION) \
	--namespace $(OBS_NS) \
	-f deploy/helm/grafana/values-dev.yaml \
	--set image.tag=$(GRAFANA_IMAGE_TAG) \
	--set 'plugins[0]=grafana-clickhouse-datasource@$(CLICKHOUSE_DATASOURCE_PLUGIN_VERSION)'

STRIMZI_ARGS := $(STRIMZI_RELEASE) $(STRIMZI_CHART) \
	--version $(STRIMZI_VERSION) \
	--namespace $(CH_NS)

KAFKA_ARGS := $(KAFKA_RELEASE) deploy/helm/kafka \
	--namespace $(CH_NS) \
	--set kafkaVersion=$(KAFKA_VERSION)

APICURIO_ARGS := $(APICURIO_RELEASE) deploy/helm/apicurio \
	--namespace $(CH_NS) \
	--set image.repository=$(APICURIO_IMAGE) \
	--set image.tag=$(APICURIO_IMAGE_TAG)

REDIS_ARGS := $(REDIS_RELEASE) deploy/helm/redis \
	--namespace $(CH_NS) \
	--set image.repository=$(REDIS_IMAGE) \
	--set image.tag=$(REDIS_IMAGE_TAG)

SIM_ARGS := $(SIM_RELEASE) deploy/helm/sim \
	--namespace $(SIM_NS) \
	--set image.repository=$(SIM_IMAGE_REPO) \
	--set image.tag=$(SIM_IMAGE_TAG)

# The data API runs in the ClickHouse namespace from the simulator image
DATA_API_ARGS = $(DATA_API_RELEASE) deploy/helm/data-api \
	--namespace $(CH_NS) \
	--set image.repository=$(SIM_IMAGE_REPO) \
	--set image.tag=$(SIM_IMAGE_TAG) \
	$(if $(DATA_API_EVALUATION),--set evaluation.enabled=$(DATA_API_EVALUATION))

.PHONY: help install lock lint format test test-slow test-all versions check-context template up-dev migrate verify-dev \
	grafana-port-forward down docker-build kind-load ch-port-forward backfill-local pm-check \
	backfill-dev dashboards gen-sql register-schemas schema-check sim-up sim-ctl sim-replay data-api-up data-api-port-forward data-api-openapi rapp-sleeping-cell rapp-energy-saving fault-counts score-rapp score-es action-log topology-republish rapp-actions-drop pipeline-check drop-run replay-errors verify-run kafka-consumers kafka-reattach \
	test-integration e2e golden-check golden-update cluster-dev wait-ingested materialize-kpi-columns

help: ## List targets
	@grep -hE '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-22s %s\n", $$1, $$2}'

install: ## Create .venv (Python from .python-version) and install exactly what uv.lock pins
	$(UV) sync --locked

lock: ## Re-resolve dependencies and update uv.lock (after editing pyproject.toml)
	$(UV) lock

lint: ## ruff check + format check
	$(UV) run --locked ruff check . && $(UV) run --locked ruff format --check .

format: ## Apply ruff fixes and formatting
	$(UV) run --locked ruff check --fix . && $(UV) run --locked ruff format .

test: ## Run pytest (fast suite: tests marked slow are skipped; see test-slow, test-all)
	$(UV) run --locked pytest -q -n auto --dist loadfile

test-slow: ## Run only the tests marked slow (full-day / multi-day runs; CI job test-slow)
	$(UV) run --locked pytest -q -m slow -n auto --dist loadfile

test-all: ## Run every test, fast and slow
	$(UV) run --locked pytest -q -m "slow or not slow" -n auto --dist loadfile

versions: ## Print pinned versions
	@grep -E '^[A-Z_]+=' deploy/versions.env

check-context: ## Fail unless kubectl's current context is EXPECTED_CONTEXT
	@current="$$(kubectl config current-context)"; \
	if [ "$$current" != "$(EXPECTED_CONTEXT)" ]; then \
		echo "current context is '$$current', expected '$(EXPECTED_CONTEXT)'"; exit 1; \
	fi; echo "context OK: $$current"

template: ## Render all releases locally (no cluster changes)
	$(HELM) template $(CH_ARGS)
	$(HELM) template $(GRAFANA_ARGS)
	$(HELM) template $(STRIMZI_ARGS)
	$(HELM) template $(KAFKA_ARGS)
	$(HELM) template $(APICURIO_ARGS)
	$(HELM) template $(REDIS_ARGS)
	$(HELM) template $(SIM_ARGS)
	$(HELM) template $(DATA_API_ARGS)

cluster-dev: ## Create the kind cluster KIND_CLUSTER (default dev, context kind-dev) from deploy/kind/dev.yaml; no-op if it exists
	@if kind get clusters 2>/dev/null | grep -qx '$(KIND_CLUSTER)'; then \
		echo "keep   kind cluster $(KIND_CLUSTER) (exists)"; \
	else \
		kind create cluster --name '$(KIND_CLUSTER)' --image '$(KIND_NODE_IMAGE)' \
			--config deploy/kind/dev.yaml --wait 5m; \
	fi
	@kubectl config use-context 'kind-$(KIND_CLUSTER)' >/dev/null
	@echo "context kind-$(KIND_CLUSTER)"

up-dev: check-context ## Install Strimzi+Kafka, Apicurio, Redis, ClickHouse (ns data) and Grafana (ns obs); idempotent
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	$(MAKE) --no-print-directory dashboards
	$(HELM) upgrade --install $(STRIMZI_ARGS) --wait --timeout 5m
	$(HELM) upgrade --install $(KAFKA_ARGS) --wait --timeout 5m
	$(KUBECTL) -n $(CH_NS) wait kafka/ran-kafka --for=condition=Ready --timeout=10m
	$(HELM) upgrade --install $(REDIS_ARGS) --wait --timeout 5m
	$(HELM) upgrade --install $(APICURIO_ARGS) --wait --timeout 10m
	$(HELM) upgrade --install $(CH_ARGS) --wait --timeout 5m
	$(HELM) upgrade --install $(GRAFANA_ARGS) --wait --timeout 5m
	deploy/scripts/register-schemas.sh $(EXPECTED_CONTEXT) $(CH_NS)
	deploy/scripts/kafka-gc-groups.sh $(EXPECTED_CONTEXT) $(CH_NS)

migrate: check-context ## Apply clickhouse/migrations/*.sql; already-applied files are skipped
	$(KUBECTL) -n $(CH_NS) wait --for=condition=Ready pod/$(CH_RELEASE)-0 --timeout=120s
	deploy/scripts/migrate.sh $(EXPECTED_CONTEXT) $(CH_NS) $(CH_RELEASE)-0

verify-dev: check-context ## Prove Grafana can query ClickHouse (read-only)
	deploy/scripts/verify-dev.sh $(EXPECTED_CONTEXT) $(OBS_NS) $(GRAFANA_RELEASE)

grafana-port-forward: check-context ## Open Grafana on http://localhost:3000
	@echo "user: admin  password: kubectl --context $(EXPECTED_CONTEXT) -n $(OBS_NS) get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d"
	$(KUBECTL) -n $(OBS_NS) port-forward svc/$(GRAFANA_RELEASE) 3000:80

# Helm never deletes CRDs; Strimzi's are cluster-scoped, so down removes them explicitly.
down: check-context ## Remove all releases, the Strimzi CRDs and the sim, obs and data namespaces (incl. PVCs, Secrets)
	-$(HELM) uninstall $(SIM_RELEASE) --namespace $(SIM_NS) --wait
	-$(HELM) uninstall $(DATA_API_RELEASE) --namespace $(CH_NS) --wait
	-$(HELM) uninstall $(GRAFANA_RELEASE) --namespace $(OBS_NS) --wait
	-$(HELM) uninstall $(CH_RELEASE) --namespace $(CH_NS) --wait
	-$(HELM) uninstall $(APICURIO_RELEASE) --namespace $(CH_NS) --wait
	-$(HELM) uninstall $(REDIS_RELEASE) --namespace $(CH_NS) --wait
	@# KafkaTopics carry the topic operator's finalizer: delete them while the operator still runs.
	-$(KUBECTL) -n $(CH_NS) delete kafkatopics.kafka.strimzi.io --all --wait --timeout=120s
	-$(HELM) uninstall $(KAFKA_RELEASE) --namespace $(CH_NS) --wait
	-$(KUBECTL) -n $(CH_NS) wait --for=delete pod -l strimzi.io/cluster=ran-kafka --timeout=180s
	-$(HELM) uninstall $(STRIMZI_RELEASE) --namespace $(CH_NS) --wait
	@# Left-over Strimzi resources can no longer be finalized (the operator is gone) and would
	@# block the CRD delete forever: drop their finalizers.
	{ $(KUBECTL) -n $(CH_NS) get kafkatopics.kafka.strimzi.io,kafkausers.kafka.strimzi.io -o name 2>/dev/null || true; } | \
		xargs -r -I{} $(KUBECTL) -n $(CH_NS) patch {} --type=merge -p '{"metadata":{"finalizers":null}}'
	$(KUBECTL) get crd -o name | { grep '\.strimzi\.io$$' || true; } | xargs -r $(KUBECTL) delete --wait
	$(KUBECTL) delete namespace $(SIM_NS) $(OBS_NS) $(CH_NS) --ignore-not-found --wait

docker-build: ## Build the simulator image locally
	docker build -f sim/Dockerfile \
		--build-arg PYTHON_IMAGE_TAG=$(PYTHON_IMAGE_TAG) \
		--build-arg UV_VERSION=$(UV_VERSION) \
		-t $(SIM_IMAGE) .

kind-load: check-context ## Load the simulator image into the kind cluster (no registry)
	@docker image inspect $(SIM_IMAGE) >/dev/null 2>&1 || { echo "$(SIM_IMAGE) not found: run make docker-build"; exit 1; }
	kind load docker-image $(SIM_IMAGE) --name $(KIND_CLUSTER)

ch-port-forward: check-context ## Expose ClickHouse HTTP on localhost:8123 (foreground)
	@echo "password: kubectl --context $(EXPECTED_CONTEXT) -n $(CH_NS) get secret clickhouse-auth -o jsonpath='{.data.password}' | base64 -d"
	$(KUBECTL) -n $(CH_NS) port-forward svc/$(CH_RELEASE) 8123:8123

backfill-local: check-context ## Run the backfill on this machine via port-forward (DAYS, RUN_ID, VALIDATE)
	deploy/scripts/backfill-local.sh $(EXPECTED_CONTEXT) $(CH_NS) $(DAYS) $(RUN_ID) $(VALIDATE)

pm-check: check-context ## Rows, completeness, checksum and sim_runs entry of one run (RUN_ID)
	deploy/scripts/pm-check.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID)

backfill-dev: check-context docker-build kind-load ## Build, load and run the backfill Job in-cluster (DAYS, RUN_ID, VALIDATE, OUTPUT)
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	deploy/scripts/backfill-dev.sh $(EXPECTED_CONTEXT) $(SIM_NS) $(DAYS) $(RUN_ID) $(VALIDATE) \
		$(SIM_IMAGE_REPO) $(SIM_IMAGE_TAG) $(OUTPUT)

dashboards: check-context ## Ship dashboards/grafana/*.json to Grafana as a ConfigMap (picked up within ~1 min)
	$(KUBECTL) create configmap grafana-dashboards-gnb-kpi-sim -n $(OBS_NS) \
		--from-file=dashboards/grafana/ --dry-run=client -o yaml | $(KUBECTL) apply -f -

gen-sql: ## Regenerate clickhouse/migrations/006 and 007 (rollup and KPI views) from the config
	$(UV) run --locked python -m sim.tools.gen_sql

schema-check: ## Schema compatibility vs BASE (default main) in a throwaway Apicurio container
	deploy/scripts/schema-check-local.sh $(or $(BASE),main)

register-schemas: check-context ## Register the schema versions of schemas/registry.json, enable BACKWARD (re-runnable)
	deploy/scripts/register-schemas.sh $(EXPECTED_CONTEXT) $(CH_NS)

sim-up: check-context docker-build kind-load ## Build, load and (re)deploy the simulator service (ns sim)
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	$(HELM) upgrade --install $(SIM_ARGS) --wait --timeout 5m
	$(KUBECTL) -n $(SIM_NS) rollout restart deploy/sim
	$(KUBECTL) -n $(SIM_NS) rollout status deploy/sim --timeout=180s

data-api-up: check-context docker-build kind-load ## Build, load and (re)deploy the data API (ns data; read-only ClickHouse user; DATA_API_EVALUATION=false turns /v1/faults off)
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	$(HELM) upgrade --install $(DATA_API_ARGS) --wait --timeout 5m
	$(KUBECTL) -n $(CH_NS) rollout restart deploy/data-api
	$(KUBECTL) -n $(CH_NS) rollout status deploy/data-api --timeout=180s

data-api-port-forward: check-context ## Open the data API on http://localhost:8080 (docs: /docs; no auth in dev)
	$(KUBECTL) -n $(CH_NS) port-forward svc/$(DATA_API_RELEASE) 8080:8080

data-api-openapi: ## Regenerate data_api/openapi.json after changing the API (CI checks it)
	$(UV) run --locked python -m data_api.openapi

rapp-sleeping-cell: check-context docker-build kind-load ## Sleeping-cell rApp: replay RUN_ID through the data API as a Job; alerts to rapp.action.v1 (RAPP_OUTPUT=kafka|jsonl)
	deploy/scripts/rapp-job.sh $(EXPECTED_CONTEXT) $(CH_NS) sleeping-cell $(RUN_ID) $(or $(RAPP_OUTPUT),kafka) \
		$(SIM_IMAGE_REPO) $(SIM_IMAGE_TAG)

action-log: check-context ## Save RUN_ID's action log (control_result JSON lines) to results/action-logs/RUN_ID.jsonl, for sim.run --actions
	deploy/scripts/action-log.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID) $(or $(OUT),results/action-logs/$(RUN_ID).jsonl) $(TIMEOUT)

rapp-actions-drop: check-context ## Delete RAPP's rapp_actions records of RUN_ID before a replay with new settings (RAPP default sleeping-cell)
	deploy/scripts/rapp-actions-drop.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID) $(or $(RAPP),sleeping-cell) $(TIMEOUT)

topology-republish: check-context ## Publish RUN_ID's topology again with the current schema (adds timezone to runs from before topology v3)
	deploy/scripts/topology-republish.sh $(EXPECTED_CONTEXT) $(CH_NS) $(SIM_NS) $(RUN_ID)

rapp-energy-saving: check-context docker-build kind-load ## Energy-saving rApp: follow paced run RUN_ID live as a Job (start it with the run); requests to rapp.action.v1
	deploy/scripts/rapp-job.sh $(EXPECTED_CONTEXT) $(CH_NS) energy-saving $(RUN_ID) $(or $(RAPP_OUTPUT),kafka) \
		$(SIM_IMAGE_REPO) $(SIM_IMAGE_TAG)

score-es: check-context ## Score energy-saving run RUN_ID against BASELINE (same seed, no rApp): criteria S1-S5 (JSON=file adds JSON)
	$(UV) run --locked python -m scoring.energy_saving --context $(EXPECTED_CONTEXT) --namespace $(CH_NS) \
		--run-id $(RUN_ID) --baseline $(BASELINE) --label "$(or $(LABEL),development)" $(if $(JSON),--json $(JSON),)

fault-counts: ## Fault counts per type from the seeded schedule, before a run exists: make fault-counts RUNS="45:90 46:14" (SEED:DAYS)
	$(UV) run --locked python deploy/scripts/fault-counts.py $(or $(RUNS),$(error RUNS="SEED:DAYS ..." is required))

score-rapp: check-context ## Score the sleeping-cell rApp's alerts on RUN_ID against the fault labels (LABEL=development|blind, RAPP_VERSION if the run has several; needs evaluation on)
	$(KUBECTL) -n $(CH_NS) exec deploy/$(DATA_API_RELEASE) -- python -m scoring.sleeping_cell \
		--api http://localhost:8080 --run-id $(RUN_ID) --label "$(or $(LABEL),development)" $(if $(RAPP_VERSION),--rapp-version $(RAPP_VERSION),) $(if $(JSON),--json -,)

sim-ctl: check-context ## Control API: make sim-ctl ARGS="start --run-id X --mode accelerated --speed max --days 90" (status|stop|speed N|seed N|run_id X|wait)
	$(KUBECTL) -n $(SIM_NS) exec deploy/sim -- python -m sim.api.client $(ARGS)

sim-replay: check-context ## Replay LOG (an action log, make action-log) into run RUN_ID: make sim-replay RUN_ID=X LOG=results/action-logs/Y.jsonl DAYS=14 SEED=42
	$(KUBECTL) -n $(SIM_NS) exec -i deploy/sim -- python -m sim.api.client start --run-id $(RUN_ID) --mode accelerated --speed max --days $(DAYS) --seed $(SEED) --replay - < $(LOG)

pipeline-check: check-context ## Done check for RUN_ID: rows, FINAL, unique keys, sim_runs, errors, lag, disk (OPTIMIZE=1 merges first)
	deploy/scripts/pipeline-check.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID) $(if $(OPTIMIZE),optimize,)

verify-run: check-context ## PASS/FAIL check of RUN_ID (status, FINAL = delivered, no dups, grid, lag 0, no errors, fault labels); exit 1 on failure
	deploy/scripts/verify-run.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID)

kafka-consumers: check-context ## State of the ClickHouse Kafka consumers: lag, partitions assigned, ok|catching-up|stuck|unassigned
	@deploy/scripts/kafka-consumers.sh $(EXPECTED_CONTEXT) $(CH_NS) | column -t -s "$$(printf '\t')"

kafka-reattach: check-context ## Repair consumers that lost their partitions (after a broker restart): DETACH/ATTACH, recorded in ingest_repairs (for RUN_ID if given); TABLES="..." forces
	REATTACH_RUN_ID=$(if $(filter command line,$(origin RUN_ID)),$(RUN_ID),) deploy/scripts/kafka-reattach.sh $(EXPECTED_CONTEXT) $(CH_NS) $(TABLES)

replay-errors: check-context ## Re-ingest ran.pm.v1 server-class errors (memory/timeout) from pm_kafka_errors into pm_1m
	deploy/scripts/replay-errors.sh $(EXPECTED_CONTEXT) $(CH_NS)

wait-ingested: check-context ## Wait until RUN_ID has finished and is fully ingested (lag 0 on every ClickHouse group); re-attaches a stuck consumer (REATTACH=0: don't); TIMEOUT s, default 900
	REATTACH=$(or $(REATTACH),1) deploy/scripts/wait-ingested.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID) $(or $(TIMEOUT),900)

drop-run: check-context ## Delete RUN_ID (pm_1m, sim_runs, ran_events, topology, rapp_actions); waits for run end + lag 0 (TIMEOUT s, default 120), else refuses; FORCE=1 skips the run-status check only
	FORCE=$(or $(FORCE),0) deploy/scripts/drop-run.sh $(EXPECTED_CONTEXT) $(CH_NS) $(RUN_ID) $(TIMEOUT)

materialize-kpi-columns: check-context ## Store the KPI input columns (kpi__*) in runs written before make migrate added them (RUN_ID, default every run; skips runs that have them)
	deploy/scripts/materialize-kpi-columns.sh $(EXPECTED_CONTEXT) $(CH_NS) $(if $(filter command line,$(origin RUN_ID)),$(RUN_ID),)

test-integration: check-context ## Run tests/integration against the kind-dev ClickHouse (throwaway db gnb_it)
	deploy/scripts/test-integration.sh $(EXPECTED_CONTEXT) $(CH_NS)

e2e: ## From zero: new kind cluster kind-e2e, up-dev, migrate, schemas, 7-day run, verify-run, data API, closed loop, down (STOP_DEV=1, KEEP=1, E2E_DAYS; CHAOS=1 adds the broker-restart and killed-simulator checks, before each release)
	deploy/scripts/e2e.sh

golden-check: ## 1-day Parquet run (no cluster), schema-validated; canonical checksum vs tests/golden/scn1-1d.json
	$(UV) run --locked python -m sim.tools.golden check

golden-update: ## Rewrite tests/golden/scn1-1d.json (intended model change or numpy minor version; same PR)
	$(UV) run --locked python -m sim.tools.golden update
