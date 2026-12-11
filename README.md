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
make up-dev        # ClickHouse in ns "data", Grafana in ns "obs"
make migrate       # apply clickhouse/migrations (re-runnable)
make verify-dev    # Grafana queries the ClickHouse smoke_test table
make grafana-port-forward   # http://localhost:3000
make down          # remove both releases and namespaces

# Simulator (Phase 1)
make backfill-dev DAYS=7 RUN_ID=scn1-dev   # build + kind-load image, run the backfill Job (ns sim)
make pm-check RUN_ID=scn1-dev              # rows, completeness, checksum, config hash (sim_runs)
make backfill-local DAYS=1 RUN_ID=local    # same, but run on this machine via port-forward
uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id t --output none
uv run python -m sim.calibrate --config config/scenario-1.v2.json --days 5   # busy-hour PRB spread
make dashboards                            # re-ship dashboards/grafana/*.json to Grafana

# Simulator image (no registry: loaded straight into the kind cluster "dev")
make docker-build  # gnb-kpi-sim:dev
make kind-load     # kind load docker-image gnb-kpi-sim:dev --name dev
```
