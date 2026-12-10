# gnb-kpi-sim

5G NR gNB KPI simulator platform: 24-hour traffic model -> 3GPP TS 28.552 counters -> Kafka -> ClickHouse (TS 28.554 KPIs) -> rApps and forecasting models, on a local k3s cluster.

- Project rules for Claude Code: `CLAUDE.md`
- Phase-by-phase prompts: `docs/phase-prompts.md`
- Scenario 1 (3 gNBs x 50 cells): `config/scenario-1.v2.json`
- PM record contract: `schemas/pm-record.schema.json`

Status: Phase 0 (skeleton).

## Quickstart

```bash
# Requires uv (https://docs.astral.sh/uv/); it installs Python 3.11 itself if needed
make install       # uv sync --locked
make lint test     # uv run ruff / uv run pytest

# Dev cluster (kubectl context must be kind-dev); pinned versions: deploy/versions.env
make up-dev        # ClickHouse in ns "data", Grafana in ns "obs"
make migrate       # apply clickhouse/migrations (re-runnable)
make verify-dev    # Grafana queries the ClickHouse smoke_test table
make grafana-port-forward   # http://localhost:3000
make down          # remove both releases and namespaces

# Simulator image (no registry: loaded straight into the kind cluster "dev")
make docker-build  # gnb-kpi-sim:dev
make kind-load     # kind load docker-image gnb-kpi-sim:dev --name dev
```
