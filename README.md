# gnb-kpi-sim

[![CI](https://github.com/vijaiks/gnb-kpi-sim/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/vijaiks/gnb-kpi-sim/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/github/license/vijaiks/gnb-kpi-sim)](LICENSE)
[![Release](https://img.shields.io/github/v/release/vijaiks/gnb-kpi-sim)](https://github.com/vijaiks/gnb-kpi-sim/releases)

Synthetic 5G NR RAN performance data for building and testing rApps, anomaly detectors and
forecasting models, without access to a live network. A statistical simulator turns a 24-hour,
persona-based traffic model into 3GPP TS 28.552 performance measurement (PM) counters for 150 NR
cells, injects labelled faults, and streams the records through Kafka into ClickHouse, where
TS 28.554 KPIs are computed as SQL views. Everything runs on a local kind cluster, and every run
is bit-for-bit reproducible from its seed and config.

It is meant for RAN automation and data science developers, researchers and students who need
realistic, labelled, standards-named PM data and the pipeline around it.

**Status:** v0.1.0, the first public release. See the [roadmap](#roadmap) for what comes next.

## Highlights

- **3GPP-named data:** 306 PM records per minute (NRCellDU and NRCellCU per cell,
  GNBCUUPFunction and PEE per gNB) carrying the TS 28.552 counters configured for scenario 1:
  3 gNBs × 50 cells, n78 TDD and n28 FDD carriers, five traffic personas.
- **Labelled faults:** outages, sleeping cells, interference, degradation and transport
  bottlenecks, with start and end labels on their own Kafka topic and the active faults on
  every record, ready for training and scoring detectors.
- **Streaming pipeline:** Kafka (Strimzi, KRaft) with an Apicurio schema registry into
  ClickHouse: 1-minute data, 15-minute and 1-hour rollups, 16 KPIs at cell and gNB level.
- **Reproducible:** same seed, config and `uv.lock` give bit-identical output on x86_64 (with
  or without AVX-512) and ARM64, checked in CI against a golden checksum.
- **Verified end to end:** `make verify-run` proves a run arrived complete and consistent;
  `make e2e` builds the platform from nothing, runs 7 days and checks them.

## Who it's for

**Solution architects**
- A working reference architecture for RAN data: simulator → Kafka → ClickHouse → KPIs → rApps.
- Design choices come with their reasons: every modelling choice in
  [ASSUMPTIONS.md](sim/engine/ASSUMPTIONS.md), and what the schema registry, golden checksums and
  pinned versions each protect in [CONTRIBUTING.md](CONTRIBUTING.md#what-protects-what) and
  [docs/reproducibility.md](docs/reproducibility.md).
- *Use case:* size and test a RAN analytics pipeline on one machine before proposing it for a
  real network.

**ML engineers**
- Generate 90 days of labelled PM data (39.66M records, about 7 GiB) from one seed: every record
  lists its active faults, and the labels give each fault's start and end time.
- Realistic daily and weekly patterns, and quiet nights that look like faults, so models face
  real false alarms.
- *Use case:* train and score an anomaly detector or a load forecaster, with ground truth
  you can trust, and reproduce the exact same dataset from its seed.

**Developers**
- One command (`make e2e`) builds the whole platform on a local Kubernetes cluster and
  verifies the data.
- 3GPP-named counters and KPI formulas as plain SQL views you can read and query.
- *Use case:* learn how TS 28.552 counters become TS 28.554 KPIs, or test a dashboard or
  data tool against realistic RAN data without access to a live network.

**rApp developers**
- Standards-named PM data streamed on Kafka, KPIs over SQL, and fault labels for scoring.
- A planned data API (v0.2.0) shaped like the O-RAN R1 data services, so rApps built here
  move to a Non-RT RIC with little change.
- *Use case:* build a sleeping-cell or energy-saving rApp, then measure its precision,
  recall and detection delay against the labelled faults.

## Architecture

```mermaid
flowchart LR
    cfg["config/scenario-1.v2.json<br/>topology, personas, faults"] --> sim
    subgraph k8s["Kubernetes (local kind cluster)"]
        sim["Simulator<br/>traffic model → TS 28.552 counters<br/>control API"]
        reg["Apicurio<br/>schema registry"]
        kafka[("Kafka<br/>ran.pm.v1 · ran.event.v1<br/>ran.topology.v1 · sim.run.v1")]
        ch[("ClickHouse<br/>pm_1m → pm_15m / pm_1h<br/>TS 28.554 KPI views")]
        redis[("Redis<br/>latest record per managed object")]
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

## Screenshot

The "Faults over KPIs" Grafana dashboard during a cell outage (red band; the cell's KPIs are
NULL while it is out of service): run `p4-90d`, 2026-01-06 08:00 to 2026-01-07 08:00 UTC, which
is one local day (00:00 to 00:00) in the scenario's timezone, America/Los_Angeles. Times on the
dashboard are UTC. More in [docs/dashboards.md](docs/dashboards.md).

![Faults over KPIs: cell outage](docs/images/faults-over-kpis-outage.png)

## Requirements

- **Machine:** 16 GB RAM; the cluster uses about 7–8 GiB. Run one cluster at a time.
- **Disk:** about 15 GiB free (container images, Kafka, ClickHouse), plus the data of long runs
  (a 90-day run is about 7 GiB in ClickHouse).
- **Time:** about 25 minutes for a first start, most of it pulling images.
- **Tools:** Docker, [kind](https://kind.sigs.k8s.io/), kubectl, helm and
  [uv](https://docs.astral.sh/uv/) (uv installs Python 3.11 itself). Pinned versions of
  everything deployed are in [`deploy/versions.env`](deploy/versions.env).
- **Tested on:** `make e2e` on Windows (WSL2), ARM64 (kind v0.33.0, Docker Desktop, 12 CPUs);
  simulator output also verified bit-identical on x86_64 CI runners. Native Linux, macOS and
  x86_64 clusters are untested; reports welcome.

## Quick start

```bash
git clone https://github.com/vijaiks/gnb-kpi-sim.git && cd gnb-kpi-sim
make cluster-dev                                     # kind cluster "dev", context kind-dev
make install up-dev migrate register-schemas sim-up  # about 15 min the first time
make sim-ctl ARGS="start --run-id demo-7d --mode accelerated --speed max --days 7"
make wait-ingested RUN_ID=demo-7d                    # run finished and fully in ClickHouse
make verify-run RUN_ID=demo-7d                       # PASS on every check
make grafana-port-forward    # http://localhost:3000, dashboard "Faults over KPIs", run demo-7d
```

`make grafana-port-forward` prints how to read the admin password from the cluster.
`make down` removes everything, and `kind delete cluster --name dev` the cluster. No cluster at
hand? `uv run python -m sim.run --config config/scenario-1.v2.json --days 1 --run-id demo
--output parquet --out out/` writes a day of data to Parquet. To check the whole platform in one
command on a throwaway cluster, run `make e2e` ([docs/e2e.md](docs/e2e.md)). Every command is in
[docs/commands.md](docs/commands.md).

## Example queries

Rollups and KPIs are parameterized views: pass the run and a time range (`from` inclusive, `to`
exclusive, UTC). `kpi_catalog` lists every KPI with its clause, formula, unit and level.

```sql
-- KPIs of all 150 cells for one day, 15-minute buckets
SELECT * FROM default.kpi_15m(run_id = 'demo-7d', from = '2026-01-06 08:00:00', to = '2026-01-07 08:00:00');

-- one cell: filters on the pm_1m sort key, so it reads far fewer rows
SELECT * FROM default.kpi_cell_15m(run_id = 'demo-7d', from = '2026-01-06 08:00:00', to = '2026-01-07 08:00:00',
    du_ldn = 'ManagedElement=gnb1001,GNBDUFunction=1,NRCellDU=17',
    cu_ldn = 'ManagedElement=gnb1001,GNBCUCPFunction=1,NRCellCU=17');

-- per gNB, 1-hour buckets
SELECT * FROM default.kpi_gnb_1h(run_id = 'demo-7d', from = '2026-01-06 08:00:00', to = '2026-01-07 08:00:00');
```

On a 90-day run (39.66M rows in `pm_1m`), the 150-cell query reads about 0.74M rows in well under
a second; the one-cell query reads 4,608 rows instead of 739,328 (`kpi_15m … WHERE cell_id = …`
cannot skip the other cells). Other views: `pm_15m`, `pm_1h`, `kpi_1h`, `kpi_cell_1h`,
`kpi_gnb_15m`, `fault_periods`, `fault_label_mismatch`.

## Faults and labels

Random faults (per cell or gNB, per day, from the seed) and scheduled ones are set under
`faults` in the config; a stadium match and outage spillover are scenario events. Each fault gets
a start and an end label on `ran.event.v1`, and each PM record lists its `active_faults`, so
labels and data can be checked against each other (`make verify-run` does). A sleeping cell
is a fault: the cell keeps broadcasting but serves nobody, and no alarm is raised. It is not
energy-saving sleep. Details:
[docs/faults.md](docs/faults.md); the model of each fault is in
[ASSUMPTIONS](sim/engine/ASSUMPTIONS.md) F1–F7 and E1–E4.

## Reproducibility

The same seed, config and `uv.lock` give bit-identical output on every CPU tested in CI (x86_64
with and without AVX-512, ARM64); `uv run python -m sim.tools.fp_probe` checks yours. numpy is
pinned below 2.5 because a numpy minor version can change sampling. Details:
[docs/reproducibility.md](docs/reproducibility.md).

## 3GPP scope and known deviations

- **Measurements:** 3GPP TS 28.552 V18.6.0 names, exactly as listed in
  `config/scenario-1.v2.json` (`pm.phase_v1_ran`). Values the spec does not define go in
  `vendor_ext` with a `VS.` prefix (for example `VS.ThpVolDl`, the volume term of the
  throughput formula, so rollups can compute throughput exactly).
- **KPIs:** TS 28.554 (V20.3.0 for the formulas cited in `sim/engine/ASSUMPTIONS.md`),
  computed in ClickHouse views; `kpi_catalog` lists each KPI with its clause and formula.
  Six operator KPIs are built from TS 28.552 counters and marked as such: DL and UL residual
  BLER, DL initial BLER, RRC setup success rate, and mean DL and UL PRB utilisation.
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

## Documentation

| Topic | Where |
|---|---|
| Every command, grouped by job | [docs/commands.md](docs/commands.md) |
| Modelling assumptions, calibration, what is not modelled | [sim/engine/ASSUMPTIONS.md](sim/engine/ASSUMPTIONS.md) |
| Faults, scenario events and labels | [docs/faults.md](docs/faults.md) |
| Dashboards | [docs/dashboards.md](docs/dashboards.md) |
| Reproducibility, golden checksum, `fp_probe` | [docs/reproducibility.md](docs/reproducibility.md) |
| `make e2e` and measured resources | [docs/e2e.md](docs/e2e.md) |
| Dead letters, replay, troubleshooting | [docs/operations.md](docs/operations.md) |
| Data API for rApps (in progress for 0.2.0; no auth in dev) | [docs/data-api.md](docs/data-api.md) |
| rApps: sleeping-cell detection (in progress for 0.2.0) | [docs/rapps.md](docs/rapps.md) |
| How the data API maps to the O-RAN R1 interface (DME-like, not R1) | [docs/r1-mapping.md](docs/r1-mapping.md) |
| Scenario config and record schemas | [config/scenario-1.v2.json](config/scenario-1.v2.json), [schemas/](schemas/) |
| Changes | [CHANGELOG.md](CHANGELOG.md) |

## Roadmap

| Version | Content |
|---|---|
| 0.1.0 (this release) | Simulator, faults and labels, Kafka → ClickHouse pipeline, KPIs, dashboards, `make e2e` |
| 0.2.0 | A DME-like data API; a sleeping-cell detection rApp scored against the fault labels; an energy-saving rApp with a simulator action handler (planned energy-saving sleep, not the sleeping_cell fault) |
| later | Anomaly rApp; forecasting (models tracked in MLflow, a forecast topic); O-RAN SC Non-RT RIC integration (R1); observability and hardening (Prometheus, Loki, Tempo, alerts, an umbrella chart) |

## Development

Architecture, design and reviews by the author; implementation phase by phase with Claude Code.
[CLAUDE.md](CLAUDE.md) holds the project rules the assistant follows and
[docs/phase-prompts.md](docs/phase-prompts.md) the prompt for each phase;
[docs/backlog.md](docs/backlog.md) lists known follow-ups. See [CONTRIBUTING.md](CONTRIBUTING.md)
for setup, checks and project rules.

History imported from the private development repo; PR numbers refer to it.

## Disclaimer

All data produced by this project is **synthetic**: it comes from a statistical model, not from
a real network or real subscribers, and is not a benchmark of any vendor's equipment. This
project is **not affiliated with or endorsed by 3GPP, ETSI or the O-RAN Alliance**; their names
are used only to say which specifications the data follows.

## License

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Security issues:
[SECURITY.md](SECURITY.md). If you use the software or its data, please cite it
([CITATION.cff](CITATION.cff)).

## Author

Vijai Kumar, Radio to Cloud: [https://radiotocloud.com](https://radiotocloud.com)
