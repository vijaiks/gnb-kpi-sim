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

**Status:** v0.2.0 adds a DME-like data API, two rApps scored on held-out seeds
(sleeping-cell detection and energy saving) and a simulator action handler that closes the
loop. See the [roadmap](#roadmap) for what comes next.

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
- **Data API and rApps:** a read-only REST API shaped like the O-RAN R1 data services, a
  sleeping-cell detection rApp and an energy-saving rApp whose sleep and wake requests the
  simulator applies from the next ROP, each scored once on a held-out seed ([rApps](#rapps)).
- **Verified end to end:** `make verify-run` proves a run arrived complete and consistent;
  `make e2e` builds the platform from nothing, runs 7 days, checks them, checks the data API
  and closes the loop with one sleep and one wake.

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
- A data API shaped like the O-RAN R1 data services ([docs/r1-mapping.md](docs/r1-mapping.md)),
  so rApps built here move to a Non-RT RIC with little change.
- *Use case:* build a sleeping-cell or energy-saving rApp, then measure its precision,
  recall and detection delay against the labelled faults.

## Architecture

```mermaid
flowchart LR
    cfg["config/scenario-1.v2.json<br/>topology, personas, faults"] --> sim
    subgraph k8s["Kubernetes (local kind cluster)"]
        sim["Simulator<br/>traffic model → TS 28.552 counters<br/>action handler · control API"]
        reg["Apicurio<br/>schema registry"]
        kafka[("Kafka<br/>ran.pm.v1 · ran.event.v1<br/>ran.topology.v1 · sim.run.v1")]
        act[("Kafka<br/>rapp.action.v1<br/>alerts · requests · results")]
        ch[("ClickHouse<br/>pm_1m → pm_15m / pm_1h<br/>TS 28.554 KPI views · rapp_actions")]
        redis[("Redis<br/>latest record per managed object")]
        api["Data API<br/>DME-like REST, read-only"]
        rapps["rApps<br/>sleeping-cell · energy-saving"]
        graf["Grafana"]
        sim -- "PM records, fault labels" --> kafka
        sim -. "schema ids" .- reg
        sim -- "paced runs" --> redis
        kafka --> ch
        ch --> api
        redis --> api
        reg -. "record schemas" .- api
        api -- "PM, KPIs, topology, actions" --> rapps
        rapps -- "alerts, cell_sleep / cell_wake" --> act
        act -- "requests" --> sim
        sim -- "control results" --> act
        act --> ch
        ch --> graf
    end
```

The simulator only produces data. Consumers read it from Kafka topics, ClickHouse or the data
API and never call into the simulator, except through its control API (start, stop, speed,
seed) and the control requests on `rapp.action.v1`, which its action handler decides at the
next ROP and answers with a control result. rApps never see the fault labels: `/v1/pm` has no
`active_faults`, and `/v1/faults` is evaluation data for the scorers only.

## Screenshot

The "Faults over KPIs" Grafana dashboard during a cell outage (red band; the cell's KPIs are
NULL while it is out of service): run `p4-90d`, 2026-01-06 08:00 to 2026-01-07 08:00 UTC, which
is one local day (00:00 to 00:00) in the scenario's timezone, America/Los_Angeles. Times on the
dashboard are UTC. More in [docs/dashboards.md](docs/dashboards.md).

![Faults over KPIs: cell outage](docs/images/faults-over-kpis-outage.png)

The "Energy saving" dashboard: energy-saving rApp 0.1.0, blind run `es-blind-s43` vs. the
no-rApp baseline, gNB 1001, night of 6 January local, times UTC. gNB power falls while up to 25
cells sleep, and the DL PRB of their n78 neighbours rises.

![Energy saving: gNB 1001, night of 6 January](docs/images/energy-saving-gnb1001.png)

## rApps

Two rApps read the simulator's data through the data API and write to `rapp.action.v1`. Each
was tuned on seed 42 only and then run once on a held-out (blind) seed with frozen settings.
Details, criteria and all runs: [docs/rapps.md](docs/rapps.md).

| rApp | Versions behind the result | Blind result |
|---|---|---|
| **Sleeping-cell detection** | rApp 0.2.1, blind seed 44 (`p4-90d-s44`, 90 days, 28 faults) | Confirmed alerts: precision 0.81, recall 0.89 (25 of 28 faults), 0.44 false confirmations per 1,000 cell-days, median detection delay 4 min; every fault flagged at least as `suspected` |
| **Energy saving** | rApp 0.1.0, blind seed 43 (`es-blind-s43`, 14 days), simulator before the `in_fault` alarm fix | **9–11 % energy saved per full night (4.23 % over 14 days), no traffic lost**; neighbour PRB at most 54 %, accessibility within tolerance; handover success **fails on 1 of 45 gNB-nights** (see below) |

**Energy-saving limitation:** the one handover failure (gNB 1001, night of 8 January, −0.28 pp
against a 0.22 pp tolerance) comes from an interaction the rApp does not handle. Sleeping
neighbours concentrate handovers onto a cell with an undetected sleeping-cell fault, where
every handover fails. The development run failed the same way. Re-evaluation with the
`in_fault` alarm fix and coordination between the two rApps, on seed 44, is planned for v0.3.0.

## Requirements

- **Machine:** 16 GB RAM; the cluster uses about 7–8 GiB (8 GiB peak in `make e2e`;
  `make e2e CHAOS=1` peaks at about 9 GiB). Run one cluster at a time.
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

Then the data API and the rApps on the same run:

```bash
make data-api-up                 # DME-like REST API in namespace data (read-only ClickHouse user)
make data-api-port-forward       # http://localhost:8080, OpenAPI docs at /docs
curl -s 'localhost:8080/v1/kpi?run_id=demo-7d&latest=true&gnb_id=1001&kpis=rrc_setup_sr,ho_success_rate'
make rapp-sleeping-cell RUN_ID=demo-7d      # replays the run as a Job; alerts to rapp.action.v1
make score-rapp RUN_ID=demo-7d LABEL=demo   # precision, recall and delays against the labels
# energy saving: a 14-day baseline without the rApp, then a paced run the rApp follows live
make sim-ctl ARGS="start --run-id demo-14d --mode accelerated --speed max --days 14"
make sim-ctl ARGS="start --run-id es-demo --mode accelerated --speed 120 --days 14"  # after demo-14d
make rapp-energy-saving RUN_ID=es-demo       # start it with the run; about 3 h at speed 120
make score-es RUN_ID=es-demo BASELINE=demo-14d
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
  Eight operator KPIs are built from TS 28.552 counters and marked as such: DL and UL residual
  BLER, DL initial BLER, RRC setup success rate, mean DL and UL PRB utilisation, the share of
  established DRBs not released abnormally (based on TS 28.554 6.5.2), and the intra-gNB
  handover success rate per NRCellRelation (based on TS 28.554 6.6.1).
- **Records:** one JSON record per managed object and ROP, with a 3GPP-style DN
  (`ManagedElement=…,GNBDUFunction=…,NRCellDU=…`), validated against
  `schemas/pm-record.schema.json`. This is not the TS 32.432 XML file format. Per-relation
  handover counters (NRCellRelation, since v0.3.0) travel in the `relations` array of their
  NRCellCU record, each with its own DN, instead of records of their own
  ([ASSUMPTIONS.md](sim/engine/ASSUMPTIONS.md) C31).

Known deviations (details and reasons in
[`sim/engine/ASSUMPTIONS.md`](sim/engine/ASSUMPTIONS.md), "Not modelled"):

- The engine is statistical (per-minute averages); there is no slot-level scheduler.
- Only the totals of sub-counters (per QoS, S-NSSAI, cause, MCS index `.X`) are reported,
  under the base name.
- Some counters are not produced: `DRB.PdcpF1Delay` (taken as 0 in the integrated DL delay
  KPI), `DRB.RlcSduLatencyDl`, and the F1-U / Xn-U / X2-U volumes of the split-gNB energy
  efficiency form. PDCP packet drops are not modelled.
- `DRB.MeanActiveUeDl` / `Ul` (and `DRB.MaxActiveUe*`) count users with an active data session,
  not what 3GPP defines: the UEs that have data waiting in the buffer at that moment. Users in a
  session spend most of their time reading or idle, so the reported values are much higher than
  a real cell would report (10–200 per cell at the busy hour instead of about 1 implied by the
  simulator's own throughput counters). The session count does follow Little's law: it grows when
  a cell is overloaded or a fault slows it down. Planned fix in v0.4.0 (docs/backlog.md).
- UL load does not change radio-unit power.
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
| Data API for rApps (no auth in dev) | [docs/data-api.md](docs/data-api.md) |
| rApps: sleeping-cell detection and energy saving, criteria and scores | [docs/rapps.md](docs/rapps.md) |
| How the data API maps to the O-RAN R1 interface (DME-like, not R1) | [docs/r1-mapping.md](docs/r1-mapping.md) |
| Scenario config and record schemas | [config/scenario-1.v2.json](config/scenario-1.v2.json), [schemas/](schemas/) |
| Changes | [CHANGELOG.md](CHANGELOG.md) |

## Roadmap

| Version | Content |
|---|---|
| 0.1.0 (done) | Simulator, faults and labels, Kafka → ClickHouse pipeline, KPIs, dashboards, `make e2e` |
| 0.2.0 (done, this release) | A DME-like data API; a sleeping-cell detection rApp scored against the fault labels; an energy-saving rApp with a simulator action handler (planned energy-saving sleep, not the sleeping_cell fault); `make e2e` checks the data API and the closed loop |
| 0.3.0 (next, Phase 5) | Handover counters per neighbour relation (NRCellRelation); active UEs from served load (Little's law); a sleeping-cell rApp that uses the per-relation failures; coordination between the rApps (energy saving avoids the neighbours of a confirmed sleeping cell); both rApps scored on fresh blind seeds (45 and 46) with the `in_fault` alarm fix; interrupted runs marked in `sim_runs`, `drop-run FORCE=1`; faster KPI queries |
| later | Forecasting (Phase 6: models tracked in MLflow, a forecast topic); anomaly rApp; O-RAN SC Non-RT RIC integration (R1); observability and hardening (Phase 7: Prometheus, Loki, Tempo, alerts, an umbrella chart) |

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
