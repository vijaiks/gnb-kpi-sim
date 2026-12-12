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

.PHONY: help install lock lint format test versions check-context template up-dev migrate verify-dev \
	grafana-port-forward down docker-build kind-load ch-port-forward backfill-local pm-check \
	backfill-dev dashboards

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-22s %s\n", $$1, $$2}'

install: ## Create .venv (Python from .python-version) and install exactly what uv.lock pins
	$(UV) sync --locked

lock: ## Re-resolve dependencies and update uv.lock (after editing pyproject.toml)
	$(UV) lock

lint: ## ruff check + format check
	$(UV) run --locked ruff check . && $(UV) run --locked ruff format --check .

format: ## Apply ruff fixes and formatting
	$(UV) run --locked ruff check --fix . && $(UV) run --locked ruff format .

test: ## Run pytest
	$(UV) run --locked pytest -q

versions: ## Print pinned versions
	@grep -E '^[A-Z_]+=' deploy/versions.env

check-context: ## Fail unless kubectl's current context is EXPECTED_CONTEXT
	@current="$$(kubectl config current-context)"; \
	if [ "$$current" != "$(EXPECTED_CONTEXT)" ]; then \
		echo "current context is '$$current', expected '$(EXPECTED_CONTEXT)'"; exit 1; \
	fi; echo "context OK: $$current"

template: ## Render both releases locally (no cluster changes)
	$(HELM) template $(CH_ARGS)
	$(HELM) template $(GRAFANA_ARGS)

up-dev: check-context ## Install ClickHouse (ns data) and Grafana (ns obs); idempotent
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	$(MAKE) --no-print-directory dashboards
	$(HELM) upgrade --install $(CH_ARGS) --wait --timeout 5m
	$(HELM) upgrade --install $(GRAFANA_ARGS) --wait --timeout 5m

migrate: check-context ## Apply clickhouse/migrations/*.sql; already-applied files are skipped
	$(KUBECTL) -n $(CH_NS) wait --for=condition=Ready pod/$(CH_RELEASE)-0 --timeout=120s
	deploy/scripts/migrate.sh $(EXPECTED_CONTEXT) $(CH_NS) $(CH_RELEASE)-0

verify-dev: check-context ## Prove Grafana can query ClickHouse (read-only)
	deploy/scripts/verify-dev.sh $(EXPECTED_CONTEXT) $(OBS_NS) $(GRAFANA_RELEASE)

grafana-port-forward: check-context ## Open Grafana on http://localhost:3000
	@echo "user: admin  password: kubectl --context $(EXPECTED_CONTEXT) -n $(OBS_NS) get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d"
	$(KUBECTL) -n $(OBS_NS) port-forward svc/$(GRAFANA_RELEASE) 3000:80

down: check-context ## Remove releases and the sim, obs and data namespaces (incl. Jobs, PVCs, Secrets)
	-$(HELM) uninstall $(GRAFANA_RELEASE) --namespace $(OBS_NS) --wait
	-$(HELM) uninstall $(CH_RELEASE) --namespace $(CH_NS) --wait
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

backfill-dev: check-context docker-build kind-load ## Build, load and run the backfill Job in-cluster (DAYS, RUN_ID, VALIDATE)
	deploy/scripts/ensure-secrets.sh $(EXPECTED_CONTEXT) $(CH_NS) $(OBS_NS) $(SIM_NS)
	deploy/scripts/backfill-dev.sh $(EXPECTED_CONTEXT) $(SIM_NS) $(DAYS) $(RUN_ID) $(VALIDATE) \
		$(SIM_IMAGE_REPO) $(SIM_IMAGE_TAG)

dashboards: check-context ## Ship dashboards/grafana/*.json to Grafana as a ConfigMap (picked up within ~1 min)
	$(KUBECTL) create configmap grafana-dashboards-gnb-kpi-sim -n $(OBS_NS) \
		--from-file=dashboards/grafana/ --dry-run=client -o yaml | $(KUBECTL) apply -f -
