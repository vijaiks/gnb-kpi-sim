# Statistical engine: modelling assumptions

This file lists every assumption the Phase 1 simulator makes, the formula that implements it, and
the config value that controls it. Constants live in `config/scenario-1.v2.json` under
`engine.model`. If that block is missing, the pydantic defaults in `sim/config/models.py`
(`ModelConfig`) apply; they use the same values. Code references point to `sim/traffic/` and
`sim/engine/`.

The engine is **statistical**. It models the per-minute averages that a gNB would report. It does
not schedule individual slots or UEs.

## Time and calendar

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| T1 | `run.start_time` is local wall-clock time in `run.timezone`. | 2026-01-05 00:00 America/Los_Angeles = 08:00 UTC | `run.start_time`, `run.timezone` |
| T2 | A run is N × 1440 consecutive **UTC** minutes. On DST days the local day has 23 or 25 hours, but the record count stays exact. | `--days N` gives N × 1440 ROPs | `run.rop_seconds` (= `pm.granularity_sec`) |
| T3 | Each hourly profile value is the level at the centre of its hour (k:30). Values are interpolated linearly per minute and wrap around midnight, so the average of each hour reproduces the configured value. | `np.interp(local_hour, k+0.5, profile, period=24)` | `personas.*.diurnal_profile` |
| T4 | Day type comes from the **local** date. Saturday, Sunday and listed holidays use `weekend_factor`; the switch happens at local midnight. | factor = `weekend_factor` if weekend/holiday else 1 | `personas.*.weekend_factor`, `calendar.*` |
| T5 | Time zones load from the pinned `tzdata` package, not the host OS, so DST rules are the same everywhere. | `sim/timeutil.py` | `uv.lock` (tzdata) |

## Traffic

| # | Assumption | Formula | Config |
|---|---|---|---|
| L1 | Active DL UEs (UEs with data in the buffer) per cell. | `peak_active_ues × load_scale × profile × day_factor × noise` | `personas.*.peak_active_ues`, `cell_groups[].load_scale` |
| L2 | `load_scale` sets the share of a persona's demand that a cell group carries. It was calibrated so the weekday busy-hour mean PRB use is about 80% for every group (see "Calibration"). | — | `cell_groups[].load_scale` |
| L3 | Offered DL load is the active UEs times the per-UE demand. Offered UL load is a fixed share of DL. | `offered_dl = active × dl_mbps_per_active_ue`; `offered_ul = offered_dl × ul_dl_ratio` | `personas.*.dl_mbps_per_active_ue`, `ul_dl_ratio` |
| L4 | Noise is AR(1) on the log scale, so minutes are correlated (about 20 minutes at φ = 0.95). The innovations are scaled so the stationary std is σ. The multiplier is exp(z − σ²/2), which has mean 1. | `z[t] = φ z[t−1] + ε`, `ε ~ N(0, σ√(1−φ²))` | `engine.noise.sigma`, `engine.model.ar1_phi` |
| L5 | Each cell has independent RNG streams from `SeedSequence(run.seed, spawn_key=(gnb_id, index, purpose))`, with separate streams for traffic and engine. Other cells never affect a cell's random numbers. | `sim/rng.py` | `run.seed` |

## Radio

| # | Assumption | Formula | Config |
|---|---|---|---|
| R1 | Per-report DL SINR is normal around the persona mean, reduced by interference from loaded neighbours. | `SINR ~ N(μ_eff, σ)`, `μ_eff = μ − 10·log10(1 + inr_full_load × c × u_nbr)` | `personas.*.sinr_db`, `engine.interference_coupling` (c), `engine.model.inr_full_load` |
| R2 | `u_nbr` is the mean **nominal** DL utilisation of the neighbours, computed without interference. Using the interference-free value avoids a circular dependency between cells in the same minute. | `u0 = clip(prb_floor + offered/C(μ))` | `neighbours.*` |
| R3 | Neighbours (mode `auto`): up to `same_group_max` in the same group, on a ring (±1, ±2, ±3), plus `cross_group_max` in the next group of the same gNB, with the index mapped proportionally. No neighbours across gNBs. | `sim/topology/build.py` | `neighbours.*` |
| R4 | SINR maps to CQI through 10%-BLER thresholds: CQI 1 at `cqi1_sinr_db`, then one CQI step per `cqi_step_db`. | thresholds = `cqi1 + step × (0..14)` | `engine.model.cqi1_sinr_db`, `cqi_step_db` |
| R5 | CQI maps to spectral efficiency through TS 38.214 Table 5.2.2.1-3 (256QAM) or 5.2.2.1-2 (64QAM). The UL uses the same table as the DL. | mean SE = Σ P(CQI = k) × SE[k] | `carriers.*.max_mod_dl` |
| R6 | CQI probabilities come from the normal CDF between thresholds (A&S 7.1.26 approximation, error below 1.5e-7). | `sim/engine/radio.py::cqi_probs` | — |
| R7 | Average MIMO rank grows by one layer per `rank_db_per_layer` above `rank_sinr_offset_db`, capped at the carrier's layer count. | `rank = clip(1 + (μ_eff − offset)/db_per_layer, 1, max_layers)` | `engine.model.rank_*`, `carriers.*.max_layers_dl/ul` |
| R8 | UL SINR is the DL SINR minus a fixed offset (lower UE transmit power). | `μ_ul = μ_eff − ul_sinr_offset_db` | `engine.model.ul_sinr_offset_db` |
| R9 | TDD air-time shares come from `tdd_pattern`; the special slot splits as DL:GP:UL symbols. For `DDDSU` with 10:2:2, DL gets 0.743 and UL 0.229. FDD gets 1.0 in each direction. | `sim/engine/radio.py::direction_fractions` | `carriers.*.tdd_pattern`, `engine.model.special_slot_symbols` |
| R10 | Capacity assumes all PRBs are used. Overhead covers DMRS, PDCCH, CSI-RS and SSB. | `C = max_prb × 12 × 14 × slots/s × SE × rank × share × (1 − overhead)`, with slots/s = 1000·SCS/15 | `carriers.*.max_prb`, `scs_khz`, `engine.model.overhead` |

## Counters

| # | Counter(s) | Formula | Config |
|---|---|---|---|
| C1 | PRB usage. PRBs available is the carrier's full PRB count in both directions, since TDD affects time, not frequency. | `u = clip(prb_floor + offered/C, 0, 1)`; `RRU.PrbUsed = u × max_prb`; `RRU.PrbAvail = max_prb`; `RRU.PrbTot = 100u` | `engine.model.prb_floor`, `carriers.*.max_prb` |
| C2 | `DRB.UEThpDl/Ul` (kbit/s): processor-sharing mean flow throughput, never below a fair share of capacity. | `C × max(1 − ρ, 1/max(active, 1)) × 1000`, ρ = offered/C | — |
| C3 | `RRC.ConnMean`: RRC-connected UEs, a fixed multiple of active UEs (most connected UEs are briefly idle). | `conn = active × rrc_conn_per_active_ue` | `engine.model.rrc_conn_per_active_ue` |
| C4 | `RRC.ConnMax`: Poisson-like peak within the minute. | `ceil(mean + z√mean)` | `engine.model.conn_max_z` |
| C5 | `RRC.ConnEstabAtt`: each connected session lasts `rrc_session_s` on average. | `Poisson(conn × 60 / rrc_session_s)` | `engine.model.rrc_session_s` |
| C6 | `RRC.ConnEstabSucc`: success falls when PRBs are congested. | `Binomial(att, p)`; p = `rrc_succ_base` up to `rrc_congestion_start_util`, then linear down to `rrc_succ_min` at 100% PRB | `engine.model.rrc_succ_*`, `rrc_congestion_start_util` |
| C7 | `TB.TotNbrDl`: DL slots in use × UEs multiplexed per slot. | `rint(u × slots/s × 60 × dl_share × min(active, max_ue_per_slot))` | `engine.model.max_ue_per_slot` |
| C8 | `TB.ErrTotalNbrDl`: initial BLER sits at the link-adaptation target and rises at poor SINR. | `Binomial(Tot, bler)`, `bler = target + extra × sigmoid((ref − μ_eff)/slope)` | `engine.model.bler_*` |
| C9 | `TB.ResidualErrNbrDl`: errors left after HARQ. Drawing from the error count guarantees residual ≤ errors ≤ total. | `Binomial(Err, bler^harq_residual_exponent)` (about 0.1% of TBs) | `engine.model.harq_residual_exponent` |
| C10 | `CARR.WBCQIDist` (16 bins, CQI 0..15): wideband CQI reports from active UEs. Any traffic produces at least one report. | `Multinomial(ceil(active × cqi_reports_per_ue_min), P(CQI))` | `engine.model.cqi_reports_per_ue_min` |
| C11 | `VS.SinrAvgDb` (vendor extension): mean DL SINR after interference. | `μ_eff` | `pm.vendor_ext` |
| C12 | Random draws per cell per day follow a fixed order: attempts, successes, TB errors, residual errors, CQI. Days are processed in order, so a run's output depends only on the seed and the config. | `sim/engine/model.py::simulate_cell` | `run.seed` |

## Calibration (D1)

`load_scale` was fitted with the real engine, using the unclipped weekday busy-hour mean
utilisation from 2026-01-05 to 2026-01-09:

| group | carrier | persona | load_scale | busy hour (local) | busy-hour PRB |
|---|---|---|---|---|---|
| dt-business, sb-business | n78 | business | 0.92 | 10:00 (also 14:00) | 80% |
| dt-station, rr-highway | n78 | transport_hub | 0.52, 0.53 | 08:00 / 17:00 | 79–80% |
| dt-stadium | n78 | stadium | 0.87 | flat 08:00–19:00 | 80% |
| sb-residential | n78 | residential | 0.55 | 20:00 | 80% |
| sb-coverage, rr-village | n28 | residential | 0.14, 0.13 | 20:00 | 78–83% |
| rr-rural | n28 | rural | 0.30 | 19:00 | 79% |

Individual minutes can still reach 100% because of the noise; the cap handles them.

## Not modelled in Phase 1

Faults, events (stadium match, spillover), mobility and handover, delay counters, UL TB counters,
QoS and cause sub-counters, GNBCUUPFunction and PEE records, slot-level scheduling.
