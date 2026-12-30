# Statistical engine: modelling assumptions

This file lists every assumption the simulator makes (Phases 1–3), the formula that implements
it, and the config value that controls it. Constants live in `config/scenario-1.v2.json`, under
`engine.model` for the radio model. If that block is missing, the pydantic defaults in
`sim/config/models.py` (`ModelConfig`) apply; they use the same values. Code references point to
`sim/traffic/`, `sim/engine/`, `sim/faults/`, `sim/events/` and `sim/labels.py`.

Where to find each model:

| Model | Sections |
|---|---|
| Traffic, active UEs (Little's law), radio, NRCellDU counters | Traffic (L1–L8), Radio (R), Counters C1–C23 |
| NRCellCU, handover and mobility | Counters C24–C30 |
| NRCellRelation (per-relation handovers) | Counters C31–C32 |
| Faults and their labels | Faults F1–F7 |
| Stadium match and outage spillover | Scenario events E1–E4 |
| Power (PEE) and CU-UP delay | gNB objects P1–P4, U1–U3 |
| KPI formulas in ClickHouse | gNB objects K1, KPIs in ClickHouse K2–K6 |
| Vendor counters (`VS.*`) | Vendor counters V1–V2 |

The engine is **statistical**. It models the per-minute averages that a gNB would report. It does
not schedule individual slots or UEs.

Every random draw comes from a numpy `Generator` seeded per object and purpose
(`sim/rng.py`). The output for a seed therefore also depends on the numpy version:
reproducibility means the same seed, config and `uv.lock` (docs/reproducibility.md). numpy is
kept below 2.5, and moving to 2.5 means regenerating the goldens in the same PR.

## Which check protects what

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

## Time and calendar

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| T1 | `run.start_time` is local wall-clock time in `run.timezone`. | 2026-01-05 00:00 America/Los_Angeles = 08:00 UTC | `run.start_time`, `run.timezone` |
| T2 | A run is N × 1440 consecutive **UTC** minutes. On DST days the local day has 23 or 25 hours, but the record count stays exact. | `--days N` gives N × 1440 ROPs | `run.rop_seconds` (= `pm.granularity_sec`) |
| T3 | Each hourly profile value is the level at the centre of its hour (k:30). Values are interpolated linearly per minute and wrap around midnight, so the average of each hour reproduces the configured value. | `np.interp(local_hour, k+0.5, profile, period=24)` | `personas.*.diurnal_profile` |
| T3a | The night floor (local hours 01–05 of `diurnal_profile`) is set per persona so that quiet cells have healthy silent periods: with integer UEs (L7) a cell is silent for a minute with P = exp(−λ(1 + 60/τ)), so the floor, not τ, sets how often a healthy cell goes quiet. Targets and results are in "Calibration: night floor". Hours 00 and 06 are unchanged; because of the interpolation (T3) the level ramps linearly between hour centres, so there is no step at 01:00 or 06:00. The profile is not normalised to a daily total: lowering the night values changes no other hour. | `python -m sim.tools.calibrate_night_floor` | `personas.*.diurnal_profile[1..5]` |
| T4 | Day type comes from the **local** date. Saturday, Sunday and listed holidays use `weekend_factor`; the switch happens at local midnight. | factor = `weekend_factor` if weekend/holiday else 1 | `personas.*.weekend_factor`, `calendar.*` |
| T5 | Time zones load from the pinned `tzdata` package, not the host OS, so DST rules are the same everywhere. | `sim/timeutil.py` | `uv.lock` (tzdata) |
| T5a | Floating point is the same on every CPU: numpy's AVX-512 SIMD versions of `exp`, `log`, `log1p`, `log10` (dispatch targets `X86_V4`, `AVX512_ICL`, `AVX512_SPR`) differ in the last bit from the versions used on AVX2 x86_64 and ARM64, so `import sim` turns them off before numpy loads, and data generation stops if numpy was imported first. | `sim/__init__.py`, `python -m sim.tools.fp_probe` | `NPY_DISABLE_CPU_FEATURES` (set by `sim`) |

## Traffic

| # | Assumption | Formula | Config |
|---|---|---|---|
| L1 | Active DL UEs (UEs with data in the buffer) per cell. | `peak_active_ues × load_scale × cell_load_mult × profile × day_factor × noise` | `personas.*.peak_active_ues`, `cell_groups[].load_scale` |
| L2 | `load_scale` sets the share of a persona's demand that a cell group carries. It was calibrated so the median cell of every group sits at 52% weekday busy-hour PRB; the per-cell offsets (L6, R11) spread the cells around it (see "Calibration"). | — | `cell_groups[].load_scale` |
| L3 | Offered DL load is the active UEs times the per-UE demand. Offered UL load is a fixed share of DL. | `offered_dl = active × dl_mbps_per_active_ue`; `offered_ul = offered_dl × ul_dl_ratio` | `personas.*.dl_mbps_per_active_ue`, `ul_dl_ratio` |
| L4 | Noise is AR(1) on the log scale, so minutes are correlated (about 20 minutes at φ = 0.95). The innovations are scaled so the stationary std is σ. The multiplier is exp(z − σ²/2), which has mean 1. | `z[t] = φ z[t−1] + ε`, `ε ~ N(0, σ√(1−φ²))` | `engine.noise.sigma`, `engine.model.ar1_phi` |
| L5 | Each cell has independent RNG streams from `SeedSequence(run.seed, spawn_key=(gnb_id, index, purpose))`, with separate streams for traffic, engine, the fixed per-cell offsets and the RRC ratio noise. Other cells never affect a cell's random numbers. | `sim/rng.py` | `run.seed` |
| L6 | Each cell has a fixed load multiplier for the whole run, on top of its group's `load_scale` (hot spots and quiet cells in the same group). Lognormal with mean 1. Drawn once from the cell's `CELL_STATIC` stream (first draw). | `cell_load_mult = exp(σ·Z − σ²/2)`, σ = 0.25 | `engine.cell_variation.load_sigma` |
| L7 | Active UEs are integers. The traffic model gives the mean active DL UEs of a minute (λ, L1, after events and faults); an M/M/∞ process per cell turns it into whole UEs: sessions arrive at λ / τ per second (Poisson count per minute, uniform offset) and last Exp(τ) s, so the stationary mean is λ (Little's law). The process is sampled at every second (a session counts at second s when start ≤ s < end): `DRB.MeanActiveUeDl` = mean of the 60 samples (0 only when all are 0), `DRB.MaxActiveUeDl` = their max; UL: Binomial(N_s, `ul_active_ue_ratio`) per second, mean and max likewise. The engine then works with the sampled mean m instead of λ: offered DL / UL load × m / λ (demand per UE unchanged), connected UEs = m × conn ratio, RRC attempts ~ Poisson(connected × 60 / `rrc_session_s`); a minute with m = 0 has no traffic, no connection and no RRC attempt. Quiet cells therefore have truly silent minutes: P(silent minute) = exp(−λ (1 + 60 / τ)) at steady load. A minute with λ = 0 (outage, sleeping cell) ends every session at its start. Each run day starts from a stationary draw (Poisson(λ) sessions, Exp(τ) residual lifetimes), so a day never depends on the one before. Streams per cell and day: counts, times (offset and lifetime, by inverse CDF) and UL are separate, so a change of λ from some minute on never changes earlier minutes; from that minute on the cell (and, through interference, its neighbours) follows a different random path. τ = 20 s is a modelling choice (bursty data sessions), not a measured value. With Little's law on (L8), sessions arriving in minute k last Exp(τ × s_k) instead, and the initial draw is Poisson(λ s); arrivals are unchanged. | `sim/traffic/active_ues.py` | `engine.model.active_session_s` (20), `ul_active_ue_ratio` |
| L8 | **Little's law** (switch `engine.active_ues`: `"traffic"`, the default, is the v0.2.0 model, where active UEs follow the traffic model only; scenario 1 uses `"littles_law"` from v0.3.0). Active UEs = arrival rate × time in system. Arrivals stay at λ / τ per second (the traffic model's demand, L1, L7). Time in system = τ × s, with s the processor-sharing stretch relative to a reference load: s = (1 − ρ_ref) / (1 − min(ρ, ρ_max)), clipped to [1, `ue_stretch_max`]. ρ = offered DL ÷ effective DL capacity of the minute (the SINR after the neighbours' interference from their nominal load, the fault SINR drop, and the transport cap). Why a reference: the traffic model's λ is calibrated on cells at their usual load, so it already includes the time in system at that load; only load above ρ_ref (0.7) makes sessions last longer than the model assumes. Scenario 1: ρ_ref 0.7, ρ_max 0.95, cap 1.5 (reached at ρ = 0.8); the cap is the largest that keeps busy-hour DRB retainability within ±10 % of v0.2.0 for every persona ("Calibration: Little's law"). The feedback "more UEs → less throughput per UE → longer sessions" is the fixed point of processor sharing, so s is closed form per minute: no iteration, no random draw (`Engine.stretch`, from the traffic model's load before the integer UEs; a cell off air gets s = 1). Effects: mean active DL UEs λ × s (integer samples, L7; s = 1 gives the v0.2.0 draws), connected UEs and every count that follows them (handover attempts, CQI reports, `DRB.SessionTime`, abnormal DRB releases C25) × s; RRC attempts come from the arrivals (connected / s, C5), so they do not change; offered and served load, PRB and UE throughput do not change below ρ_max. **Abandonment:** above ρ_max the cell cannot carry the load: the share α = 1 − ρ_max × capacity / offered of the offered load abandons. Its volume is lost (served DL = min(offered × (1 − α), capacity), UL in the same proportion). Users who give up stop sending, and their DRBs are released normally on inactivity, so abandonment adds no abnormal release (`DRB.RelActNbr`); TS 28.552 has no measurement for normal DRB releases. Healthy cells stretch in about 7 % of cell-minutes (day 0) and abandon in about 2 %; interference and transport faults push ρ up, so active and connected UEs rise there (docs/faults.md). | `sim/engine/model.py::ue_stretch`, `abandoned_share`; `sim/engine/day.py::Engine.stretch` | `engine.active_ues`, `engine.model.ue_stretch_rho_ref` (0.7), `ue_stretch_rho_max` (0.95), `ue_stretch_max` (1.5) |

## Radio

| # | Assumption | Formula | Config |
|---|---|---|---|
| R1 | Per-report DL SINR is normal around the cell mean (persona mean + R11 offset), reduced by interference from loaded neighbours. | `SINR ~ N(μ_eff, σ)`, `μ_eff = μ_cell − 10·log10(1 + inr_full_load × c × u_nbr)` | `personas.*.sinr_db`, `engine.interference_coupling` (c), `engine.model.inr_full_load` |
| R2 | `u_nbr` is the mean **nominal** DL utilisation of the neighbours, computed without interference. Using the interference-free value avoids a circular dependency between cells in the same minute. A neighbour in outage contributes 0 (switched off); a sleeping neighbour contributes its idle floor (common channels still on, no traffic). | `u0 = clip(idle_prb_floor + offered/C(μ_cell))` | `neighbours.*` |
| R3 | Neighbours (mode `auto`): up to `same_group_max` in the same group, on a ring (±1, ±2, ±3), plus `cross_group_max` in the next group of the same gNB, with the index mapped proportionally. No neighbours across gNBs. | `sim/topology/build.py` | `neighbours.*` |
| R4 | SINR maps to CQI through 10%-BLER thresholds: CQI 1 at `cqi1_sinr_db`, then one CQI step per `cqi_step_db`. | thresholds = `cqi1 + step × (0..14)` | `engine.model.cqi1_sinr_db`, `cqi_step_db` |
| R5 | CQI maps to spectral efficiency through TS 38.214 Table 5.2.2.1-3 (256QAM) or 5.2.2.1-2 (64QAM). The UL uses the same table as the DL. | mean SE = Σ P(CQI = k) × SE[k] | `carriers.*.max_mod_dl` |
| R6 | CQI probabilities come from the normal CDF between thresholds (A&S 7.1.26 approximation, error below 1.5e-7). | `sim/engine/radio.py::cqi_probs` | — |
| R7 | Average MIMO rank grows by one layer per `rank_db_per_layer` above `rank_sinr_offset_db`, capped at the carrier's layer count. | `rank = clip(1 + (μ_eff − offset)/db_per_layer, 1, max_layers)` | `engine.model.rank_*`, `carriers.*.max_layers_dl/ul` |
| R8 | UL SINR is the DL SINR minus a fixed offset (lower UE transmit power). | `μ_ul = μ_eff − ul_sinr_offset_db` | `engine.model.ul_sinr_offset_db` |
| R9 | TDD air-time shares come from `tdd_pattern`; the special slot splits as DL:GP:UL symbols. For `DDDSU` with 10:2:2, DL gets 0.743 and UL 0.229. FDD gets 1.0 in each direction. | `sim/engine/radio.py::direction_fractions` | `carriers.*.tdd_pattern`, `engine.model.special_slot_symbols` |
| R10 | Capacity assumes all PRBs are used. Overhead per direction follows the TS 38.306 4.1.2 peak-rate values for FR1: DL 0.14 (PDCCH, DMRS, CSI-RS, SSB), UL 0.08 (DMRS, PUCCH). | `C = max_prb × 12 × 14 × slots/s × SE × rank × share × (1 − OH_dir)`, with slots/s = 1000·SCS/15 | `carriers.*.max_prb`, `scs_khz`, `engine.model.overhead_dl`, `overhead_ul` |
| R11 | Each cell has a fixed SINR offset for the whole run (site geometry, coverage quality), added to the persona mean. Normal, mean 0, sd 3 dB. Drawn once from the cell's `CELL_STATIC` stream (second draw). | `μ_cell = personas.*.sinr_db.mean + N(0, sd)` | `engine.cell_variation.sinr_offset_sd_db` |

## Counters

| # | Counter(s) | Formula | Config |
|---|---|---|---|
| C1 | PRB usage (`RRU.PrbDl/Ul` is the TS 28.552 V18.6.0 name of 5.1.1.2.1/2; earlier releases named it `RRU.PrbTotDl/Ul`). An idle cell still uses PRBs for common channels (SSB, SIB, paging; PUCCH and PRACH on the UL), so utilisation has a per-carrier floor (default 5%) in both directions. PRBs available is the carrier's full PRB count in both directions, since TDD affects time, not frequency. | `u = clip(idle_prb_floor + offered/C, 0, 1)`; `RRU.PrbUsed = u × max_prb`; `RRU.PrbAvail = max_prb`; `RRU.PrbDl = 100u` | `carriers.*.idle_prb_floor`, `carriers.*.max_prb` |
| C2 | `DRB.UEThpDl/Ul` (kbit/s): processor-sharing mean flow throughput, never below a fair share of capacity. | `C × max(1 − ρ, 1/max(active, 1)) × 1000`, ρ = offered/C | — |
| C2a | `VS.ThpVolDl/Ul` (kbit) and `VS.ThpTimeDl/Ul` (ms): the volume and time terms of the TS 28.552 5.1.1.3.1/3 throughput formula (ThpVolDl / ThpTimeDl), carried as vendor extensions so `pm_15m`/`pm_1h` can compute throughput exactly as Σvol / Σtime. TS 28.552 defines only the ratio as a measurement, so no 3GPP name exists for the terms. The volume is the traffic served above the idle floor in the minute; the time follows from C2, so vol / time × 1000 reproduces `DRB.UEThp*` up to rounding. | `vol = max(u − floor, 0) × C × 60 × 1000`; `time = vol / thp × 1000` | `pm.vendor_ext`, `aggregation.ratio` on `DRB.UEThp*` |
| C3 | `RRC.ConnMean`: RRC-connected UEs = active UEs × a ratio. The ratio has a per-persona base value at the busy hour and rises when traffic is low: at night most connected UEs are idle background apps that keep a connection, while at the busy hour more of the connected UEs have data to send. Small AR(1) noise (mean 1) comes from the cell's own `RRC_RATIO` stream. Bases: business 2.0, residential 3.0, transport_hub 1.8 (short sessions), stadium 1.5, rural 2.5. | `conn = active × ratio`; `ratio = base × (1 + rrc_conn_night_boost × (1 − shape)) × noise`; `shape = profile × day_factor / max(profile)` in [0, 1]; noise = `exp(z − σ²/2)`, AR(1) with `ar1_phi` | `personas.*.rrc_conn_per_active_ue`, `engine.model.rrc_conn_night_boost` (0.8), `rrc_conn_noise_sigma` (0.05) |
| C3a | `DRB.MeanActiveUeDl` (NRCellDU): the traffic model's active DL UEs (L1), reported as is. `RRC.ConnMean / DRB.MeanActiveUeDl` for the same cell and minute is the C3 ratio: about the base at the busy hour, up to about 1.8 × base at night. | `active` | — |
| C4 | `RRC.ConnMax`: Poisson-like peak within the minute. | `ceil(mean + z√mean)` | `engine.model.conn_max_z` |
| C5 | `RRC.ConnEstabAtt`: each connected session lasts `rrc_session_s` on average. Under Little's law (L8) the attempts come from the arrivals, conn / s, so the longer sessions add none. | `Poisson(conn / s × 60 / rrc_session_s)` (s = 1 in traffic mode) | `engine.model.rrc_session_s` |
| C6 | `RRC.ConnEstabSucc`: a baseline setup failure rate (0.3%) that rises at low SINR (radio failures, RACH/Msg3 loss), times a congestion failure above 85% PRB. | `Binomial(att, p)`; `p = (1 − f_radio)(1 − f_cong)`; `f_radio = rrc_fail_base + rrc_fail_low_sinr_extra × sigmoid((rrc_fail_sinr_ref_db − μ_eff)/rrc_fail_sinr_slope_db)`; `f_cong` = 0 up to `rrc_congestion_start_util`, then linear to `rrc_congestion_fail_max` at 100% PRB | `engine.model.rrc_fail_*`, `rrc_congestion_*` |
| C7 | `TB.TotNbrDl`: DL slots in use × UEs multiplexed per slot. | `rint(u × slots/s × 60 × dl_share × min(active, max_ue_per_slot))` | `engine.model.max_ue_per_slot` |
| C8 | `TB.ErrTotNbrDl`: initial BLER sits at the link-adaptation target and rises at poor SINR. | `Binomial(Tot, bler)`, `bler = target + extra × sigmoid((ref − μ_eff)/slope)` | `engine.model.bler_*` |
| C9 | `TB.ResidualErrNbrDl`: errors left after HARQ. Drawing from the error count guarantees residual ≤ errors ≤ total. With exponent 3 the residual/total ratio is bler⁴: about 1.2e-4 at good SINR (≥ 10 dB), 6.5e-4 at 5–10 dB, and up to ~7e-3 below 0 dB. | `Binomial(Err, bler^harq_residual_exponent)` | `engine.model.harq_residual_exponent` |
| C10 | `CARR.WBCQIDist` (16 bins, CQI 0..15): wideband CQI reports from active UEs. The sample size per minute is n = ceil(active UEs × `cqi_reports_per_ue_min`); 600 per minute is one periodic CSI report every 100 ms per active UE. RRC-connected but idle UEs do not report. Any traffic produces at least one report. | `Multinomial(n, P(CQI))` | `engine.model.cqi_reports_per_ue_min` |
| C11 | `VS.SinrAvgDb` (vendor extension): mean DL SINR after interference. | `μ_eff` | `pm.vendor_ext` |
| C12 | Random draws per cell per day follow a fixed order: attempts, successes, TB errors, residual errors, CQI. Days are processed in order, so a run's output depends only on the seed and the config. | `sim/engine/model.py::simulate_cell` | `run.seed` |
| C13 | Phase 3 counters draw from their own per-cell stream (`ENGINE_P3`) in a fixed order: UL TB errors, UL residuals, PDSCH MCS, PUSCH MCS, PRB samples. Phase 2 counters keep their stream and draws, so with no faults and events they are bit-identical to Phase 2 (tests/test_regression_phase2.py). | `sim/engine/model.py::simulate_cell` | `run.seed` |
| C14 | `CARR.PDSCHMCSDist` / `PUSCHMCSDist`: one bin per MCS index of the TS 38.214 table of the carrier's SE model (256QAM: Table 5.1.3.1-2, 28 bins). Every TB of the minute is one sample (n = `TB.TotNbrDl` / `TB.TotNbrUl`). The SINR threshold of MCS k is its spectral efficiency (Qm × R / 1024) mapped onto the CQI SE → SINR thresholds (R4) by linear interpolation; rank and table sub-bins are not split. UL uses the UL SINR (R8). | `Multinomial(n, P(MCS))` | `pm.phase_v1_ran.*.mcs_table`, `bin_count` |
| C15 | `RRU.PrbTotDlDist` (10 bins of 10%): 60 one-second samples per available minute. Samples are util + α·y with y ~ N(0, sd) centred per minute and α ≤ 1 chosen so samples stay in [0, 1]; the sample mean equals `RRU.PrbDl` exactly before binning (invariant), so the bin-midpoint mean is within 5 points of it. No samples while the cell is out of service. | `sim/engine/model.py::prb_second_samples` | `engine.model.prb_second_sd` (0.08) |
| C16 | `DRB.MeanActiveUeUl` and `DRB.MaxActiveUeDl/Ul` come from the per-second integer samples (L7): UL = Binomial(N_s, ratio) per second; mean and max over the minute. Without the samples (engine unit tests only) the fallback is UL = DL × ratio and max = ceil(mean + z√mean), as C4. | `sim/traffic/active_ues.py::minute_stats` | `engine.model.ul_active_ue_ratio` (0.6), `active_max_z` (2, fallback only) |
| C17 | `DRB.RlcSduDelayDl` (0.1 ms): queueing in the DU on the DL PRB load, ρ limited to 0.95 so the delay stays finite (max 20 × base). | `10 × base / (1 − min(u, ρ_max))` | `engine.model.rlc_delay_base_ms` (2 ms), `queue_rho_max` (0.95) |
| C18 | `DRB.AirIfDelayDl` (0.1 ms): the first transmission plus HARQ retransmissions at the initial BLER, in slots of the carrier numerology (0.5 ms at 30 kHz, 1 ms at 15 kHz). | `10 × slot_ms × (air_if_delay_slots + bler × harq_rtt_slots)` | `engine.model.air_if_delay_slots` (2), `harq_rtt_slots` (8) |
| C19 | `TB.TotNbrUl`, `TB.ErrTotNbrUl`, `TB.ResidualErrNbrUl`: as C7–C9 on the UL (UL slots, UL active UEs, UL SINR). `TB.TotNbr*` and `TB.ErrTotNbr*` are the totals over the `.X` (MCS) sub-counters of TS 28.552, reported under the base name. | — | — |
| C20 | `RACH.PreambleACell` / `BCell` (DER, 5.1.1.20.1): mean preambles per second over the ROP, integer. Contention-based preambles come from RRC setup attempts (with retransmissions); a share uses group B. `RACH.PreambleDedCell` comes from incoming handovers (step 5). | `rint(att × per_attempt / 60 × (1 − b))`, `rint(… × b)` | `engine.model.rach_preambles_per_attempt` (1.1), `rach_group_b_share` (0.1) |
| C21 | `CellAvailNRCellDU` (5.1.4.1.4): 100 when the cell is in service for the whole ROP, 0 during an outage (faults are on the minute grid). Cell availability over a period = Σ / ROP count. | — | — |
| C22 | Fault effects in the engine: SINR − fault drop (interference, degradation). Transport cap: served load ≤ cap × capacity, PRB use follows the served load (`u = floor + min(offered, cap·C)/C`), UE throughput uses the capped capacity (`C2` with cap·C). Outage: every radio counter 0, `RRU.PrbAvailDl/Ul` = 0, `RRU.PrbDl/Ul` = 0, no PRB samples, no MCS samples. | `sim/engine/model.py` | `faults.*` |
| C23 | PRB utilisation over a period is weighted by PRBs available: the `RRU.PrbDl/Ul` rollup is Σ(PrbDl × PrbAvail) / Σ PrbAvail and the PRB KPIs are Σ PrbUsed / Σ PrbAvail, so outage minutes (PrbAvail = 0) drop out instead of pulling the mean to 0. A period with no available PRBs is NULL. Delays roll up weighted by TB count. | `weighted_avg` | `pm.phase_v1_ran.*.weight` |
| C24 | UE context and DRB setup follow RRC setup: UECNTX attempts ~ Binomial(RRC setups, 0.9), successes ~ Binomial(att, 1 − fail); DRB attempts = UECNTX successes + Binomial(UECNTX successes, DRBs per context − 1); DRB success ~ Binomial(att, (1 − base fail) × (1 − congestion)), with the same PRB-load congestion term as RRC (C6). | `sim/engine/cu.py::cell_cu` | `uecntx_per_rrc_setup`, `uecntx_fail`, `drbs_per_context`, `drb_fail_base` |
| C25 | `DRB.SessionTime` = active UEs × DRBs per context × 60 s per minute. Abnormal releases with data in the buffer (`DRB.RelActNbr`) ~ Poisson(session seconds × (base + low-SINR extra × w)), w = the RRC failure sigmoid of C6 (0..1, high at low SINR). Under Little's law (L8) the session seconds grow with the stretch and the releases with them (same hazard per second); abandoning sessions add none. | `cell_cu` | `drb_drop_per_session_s`, `drb_drop_low_sinr_extra_per_s` |
| C26 | Radio link failures ~ Poisson(connected UEs × (base + low-SINR extra × w) / 60) per minute, each one an `RRC.ReEstabAtt`; successes ~ Binomial(att, 0.9), split with / without UE context 85 / 15, so with + without ≤ attempts. | `cell_cu` | `rlf_per_conn_hour`, `rlf_low_sinr_extra_per_conn_hour`, `reestab_success`, `reestab_with_context_share` |
| C27 | Outage start (deterministic): in the first outage minute the cell releases all DRBs active in the minute before (`DRB.RelActNbr` += rint(active × DRBs per context), active = the sampled UEs of that minute, L7; at a day's first minute the modelled mean), and rint(0.6 × connected UEs) re-establishment attempts land on its neighbours that are neither in outage nor sleeping, split equally (remainder to the first neighbours in list order). No other abnormal releases are counted during the outage (no traffic). | `outage_bursts` | `reestab_outage_share` |
| C28 | Handovers: per source cell and minute, attempts ~ Poisson(connected UEs × rate / 60), rate by persona mobility (low 0.5, medium 2, high 6 per connected UE-hour); Binomial(attempts, 0.1) are inter-gNB (to cells outside the scenario), the rest go to a neighbour chosen with equal probability among neighbours not in outage. With no eligible neighbour the UE stays (no attempt). Failure probability = base + load term of the target (0 below 80 % DL PRB, linear to 0.1 at 100 %) + low-SINR extra × w(source); a handover to a **sleeping** target always fails (base: `ho_fail_base`, or the relation's own rate when relation variation is on, C32). A target in energy-saving sleep is not eligible (A5), so it gets no attempts. Counters are on the source: `MM.HoExeIntraReq/Succ`, `MM.HoExeInterReq/Succ`; the intra-gNB ones also per relation (C31). Per minute, Σ outgoing intra-gNB attempts = Σ incoming over all cells (checked). | `sim/engine/cu.py::handovers` | `ho_rate_per_conn_hour`, `ho_inter_gnb_share`, `ho_fail_*` |
| C29 | Inter-gNB handovers into the scenario come from outside at the same rate as they leave: incoming external ~ Poisson(λ × inter share) per cell. Contention-free random access is used by Binomial(incoming intra + external, 0.8) handovers. | `handovers` | `ho_cfra_share` |
| C30 | RACH preambles: the standard counters `RACH.PreambleACell/BCell/DedCell` keep the spec's integer per-second mean over the ROP, = rint(count / 60), so they are 0 whenever fewer than 30 preambles arrive in a minute (DedCell in every minute of scenario 1). The raw counts per ROP are vendor counters `VS.RACH.PreambleACellCnt/BCellCnt/DedCellCnt` (rollup: sum), so rates roll up without rounding loss. Every record: standard = rint(VS count / 60). Counts: A + B = rint(RRC attempts × 1.1), B = rint(that × 0.1); Ded = contention-free incoming handovers. PDCP SDU volume (`DRB.PdcpSduVolumeDL/UL`, NRCellCU) = rint(served kbit / 1000) Mbit. | `simulate_cell`, `cell_cu` | `rach_preambles_per_attempt`, `rach_group_b_share`, `pm.vendor_ext` |
| C31 | **NRCellRelation measurements.** `MM.HoExeIntraReq` and `MM.HoExeIntraSucc` (TS 28.552 V18.6.0 5.1.1.6.2.1–2, measurement object class "NRCellCU; NRCellRelation") are also reported per neighbour relation: one NRCellRelation per neighbour of the cell (all intra-gNB in scenario 1, `neighbours.cross_gnb` is false), DN `pm.dn_format.NRCellRelation`, whose RDN value is the adjacent cell's index in the same gNB. The values are the target allocation and outcome draws of C28, so the relations of a cell sum to its `MM.HoExeIntraReq/Succ` in every minute (checked), and adding them changed no other value (golden `pm_base`). TS 28.552 has no intra-gNB failure measurement: failures are Req − Succ. Inter-gNB handovers go to cells outside the scenario, which have no relation here, so `MM.HoExeInter*` stay per cell. **Deviation (transport only):** a real gNB reports each NRCellRelation as a measured object of its own; the simulator carries them in the `relations` array of the parent NRCellCU record (pm-record schema version 3), each with its own DN and the standard names. Separate records would multiply the records per minute by 4.9 (306 → 1,496) for 2 values each. Consumers get one row per relation from the ClickHouse views `pm_relation_1m`, `pm_relation_15m` and `pm_relation_1h` (target cell derived from the relation DN) and from the data API (`/v1/relations`, data type `relation`). | `handovers`, `RecordBuilder._relations` | `pm.phase_v1_ran.NRCellRelation`, `pm.dn_format.NRCellRelation` |
| C32 | **Relation variation** (switch `engine.relation_variation.enabled`, on in scenario 1 from v0.3.0). Real neighbour relations differ: each relation gets a fixed base failure probability for the run instead of `ho_fail_base`: `ho_fail_base` × lognormal (mean 1, σ `fail_sigma` 0.5), or, for a **problem relation** (probability `problem_share` 0.01, about 12 of 1,190), uniform in [`problem_fail_min`, `problem_fail_max`] = [0.3, 0.6] (e.g. PCI confusion or a wrong relation). The load and low-SINR terms of C28 are added on top (capped at 1); a sleeping target still fails always. Drawn once per source cell from its own `RELATIONS` stream in a fixed order (normals, then problem uniforms, then rate uniforms, one per relation, all drawn), so no other stream moves: with the switch on, only `MM.HoExeIntraSucc` (cell and relation) changes. Off: the C28 model, bit-identical. | `sim/topology/variation.py::relation_fail_base` | `engine.relation_variation.*` |
## Faults (Phase 3)

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| F1 | Random faults are drawn per target and run day from their own stream `SeedSequence(seed, spawn_key=(gnb_id, index, FAULTS, day))` (gNB-level targets use index 0). Per cell and fault type: count ~ Poisson(rate), then start minute ~ U{0..1439}, duration ~ U{lo..hi}, parameters ~ U(lo, hi) (rounded to 0.01). A day's draws never depend on other days or on the run length, so realtime and backfill runs produce the same faults. | `sim/faults/schedule.py` | `faults.random.*`, `run.seed` |
| F2 | Scheduled faults are placed as configured. A start without an offset is local time in `run.timezone`; times in a DST gap or overlap are rejected at config load. | `local_to_utc_strict` | `faults.scheduled[]` |
| F3 | One fault per cell at a time. Processing order: carry-over from earlier days, scheduled faults starting this day, gNB-level random faults (gNB order, then start), cell random faults (cell index, then start). A random candidate that overlaps an accepted fault, or any scheduled fault of the run, on a shared cell is **dropped whole, never cut short**, so every label carries the span the engine applied. Scheduled faults always win, also over random faults drawn on earlier days. | `FaultSchedule._generate` | — |
| F4 | `active_faults` and the label's `target_dns` list direct targets only: a cell fault lists the cell's NRCellDU and NRCellCU records; `transport_bottleneck` lists the gNB's GNBCUUPFunction record and the DU and CU records of all its cells. PEE records never list faults, and CU-UP records list only transport faults; consumers relate cell faults to gNB records through `gnb_id`. | `sim/faults/model.py::target_dns` | — |
| F5 | Fault effects per minute: `cell_outage` and `sleeping_cell` remove the cell's traffic (active UEs, offered DL/UL); `interference_spike` lowers SINR by its drop; `gradual_degradation` lowers SINR by min(drift × (t − start + 1)/1440, max) dB and recovers at the end; `transport_bottleneck` caps the capacity of every cell of the gNB at `capacity_cap_pct`. | `sim/faults/apply.py` | `faults.random.*.sinr_drop_db`, `sinr_drift_db_per_day`, `sinr_drift_max_db` (9 dB), `capacity_cap_pct` |
| F6 | Labels on `ran.event.v1` (key `fault_id`, so the start and end of one id stay in order): the start label is published before the ROP of the first active minute, the end label before the ROP of the end minute. A fault or event still running when the run stops (stop, failure, or the last day) gets an end label with `truncated: true` and `end` = the real stop time (run start + ROPs produced); one that ends exactly at the stop time ends normally. Faults that never started in the run get no labels. Every record's `active_faults` equals the ids of the fault labels active in its ROP whose `target_dns` include its DN (checked over whole runs in tests/test_labels.py). | `sim/labels.py` | — |
| F7 | ClickHouse keeps the labels in `ran_events` (ReplacingMergeTree on (run_id, fault_id, phase), version `published_at`, so a re-delivered label collapses). `fault_periods(run_id, from, to)` pairs start and end labels per fault / event (`label_status` ok / open / no_start / bad_end). `fault_label_mismatch(run_id)` lists every (record, ROP, fault) where `active_faults` and the labels disagree; `make verify-run` fails unless it is empty and every label status is ok. ROP times in the check step by the run's `granularity_sec`. | `clickhouse/migrations/013_ran_events.sql` | — |

## Scenario events (Phase 3)

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| E1 | Crowd event (stadium match): every matching weekday, [start, end) local time; active UEs and offered DL/UL of the target group × m(t), ramped linearly at both ends, so m > 1 in every minute of the occurrence. RRC-connected UEs follow active UEs. | `m = 1 + (M − 1) × min(1, (t − start + 1)/ramp, (end − t)/ramp)` | `events[type=crowd].load_multiplier` (6), `ramp_minutes` (45), `recurrence` |
| E2 | Order when events and faults overlap: the event multiplier first (what users demand), then the fault effect (what the network serves). An outage on a stadium cell during a match spills the match load. | `sim/pipeline.py` | — |
| E3 | Spillover of an outage: each eligible neighbour (not in outage, not sleeping) is asked for an equal part of `absorb_share` × the outage cell's offered DL and takes at most its headroom = max(0, C_nom × (1 − idle_prb_floor) − own offered DL), where C_nom is the interference-free DL capacity with the neighbour's own fault SINR drop and transport cap (as R2; this avoids a SINR ↔ load loop). The rest is lost. Active UEs and UL move in the same proportion as DL. When several outages ask the same neighbour in the same minute, its headroom is split **pro-rata** to their requests (each × min(1, headroom / total requests)), not first-come. "Absorbed" is offered load handed over to the neighbour; the engine's processor-sharing model (C2) then decides how much of the neighbour's offered load is served. Per outage minute: served (0) + absorbed + lost = offered. A sleeping cell's traffic is lost, not spilled. | `sim/faults/traffic.py` | `events[type=spillover].absorb_share` (0.7) |
| E4 | Labels on `ran.event.v1` (type `scenario_event`): one start and one end label per crowd occurrence (`ev-<event_id>-<local date>`, kind from `events[].kind`, target = DU and CU DNs of the group's cells) and per outage spillover (`ev-spill-<fault_id>`, kind `spillover`, `parent_fault_id`, target = the outage cell's neighbours, same span as the outage). Scenario events are context and never appear in `active_faults`. | `sim/events/scenario.py` | `events[]` |

## gNB objects: GNBCUUPFunction and PEE (Phase 3)

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| P1 | Radio unit input power of one cell per second: idle + (max − idle) × u, u = its DL PRB use in that second (the 60 one-second samples behind `RRU.PrbTotDlDist`, whose mean is `RRU.PrbDl`); sleep power while the cell is in outage or in energy-saving sleep (A5). A sleeping cell (fault) stays on at idle-level PRB use. Linear load model in the style of the EARTH model; UL load does not change power. | `sim/engine/gnb.py::cell_power_s` | `carriers.*.power_model_w` (n78: 300 / 1000 / 60 W, n28: 150 / 400 / 30 W) |
| P2 | gNB power per second = baseband (constant) + Σ cell radio unit power. The 800 W baseband value is an illustrative configurable constant, not a measured or vendor figure. PEE records are per gNB (`ManagedElement=gnb<id>`) and cover the whole node. | `gnb_minutes` | `gnb_baseband_w` (800 W) |
| P3 | `PEE.AvgPower` / `MinPower` / `MaxPower` = mean / min / max of the 60 one-second gNB power values of the ROP, each rounded to 0.1 W, so Min ≤ Avg ≤ Max. `PEE.Energy` = AvgPower × granularity (s) / 3.6e6 kWh, computed from the reported AvgPower, so the identity holds exactly on every record. | `gnb_minutes`, `energy_kwh` | `pm.granularity_sec` |
| P4 | Bounds checked on every record: all cells asleep + baseband ≤ MinPower and MaxPower ≤ all cells at max + baseband. | `check_gnb` | — |
| U1 | `DRB.PdcpSduDelayDl` (CU-UP, 0.1 ms): one DL PDCP queue per gNB that drains into its cells over the transport. ρ = Σ min(offered DL, DL capacity) / Σ (transport cap × DL capacity) over the gNB's cells in service (outage cells add 0 to both). Delay = base / (1 − min(ρ, 0.95)) (as C17). No transport fault: ρ is the radio load; a transport cap of 30 % raises ρ above the limit, so the delay goes to base / 0.05. The limit makes the delay flat at 20 ms under any heavy cap; a real CU-UP would also drop packets there, which is not modelled (backlog: a DL PDCP drop measurement from TS 28.552). | `gnb_minutes` | `pdcp_delay_base_ms` (1 ms), `queue_rho_max` (0.95) |
| U2 | `VS.PdcpSduNbrDl` = rint(Σ PDCP SDU volume of the gNB's cells (kbit) / SDU size); weight of the delay rollup (V1). | `gnb_minutes` | `pdcp_sdu_kbit` (11.2 kbit = 1400 bytes) |
| U3 | No SDUs in a ROP: the mean delay is undefined, so `DRB.PdcpSduDelayDl` is left out of the record (not reported as 0), and the rollup over a period with Σ SDUs = 0 is NULL (`weighted_avg`). | `RecordBuilder` | — |
| K1 | `data_energy_efficiency` (TS 28.554 V20.3.0 6.7.1, EE_MN,DV, non-split gNB form) = Σ (`DRB.PdcpSduVolumeDL` + `DRB.PdcpSduVolumeUL`) over the gNB's NRCellCU / Σ `PEE.Energy`, in **bit/J** as the spec states. The volumes are Mbit (TS 28.552) and the energy kWh, so the view multiplies by 1e6 / 3.6e6 = 1/3.6. Deviation: the spec gives the type as integer, the view returns the unrounded decimal value (rounding bit/J would lose nothing useful but makes hand checks to 1e-9 impossible). Form: the spec has a non-split-gNB form (PDCP SDU volumes) and a split-gNB form (F1-U + Xn-U + X2-U PDCP SDU volumes); the simulator models a CU/DU split by DN, but only the non-split-form counters are produced, so the view uses the non-split form. The split-gNB form (F1-U / Xn-U / X2-U volumes) needs counters that are not produced. | KPI `scale` | `pm.derived_kpis_clickhouse` |

## KPIs in ClickHouse (Phase 3)

All KPI views are generated from `pm.derived_kpis_clickhouse` (`make gen-sql`). Clauses are from
TS 28.554 V20.3.0. Every KPI is computed from sums over the whole rollup period (never an
average of per-minute ratios); a weight or denominator that sums to 0 gives NULL, never 0 or NaN.

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| K2 | `dl_delay_du` = DLDelay_gNBDU_Cell (6.3.1.3.1) = `DRB.RlcSduDelayDl` + `DRB.AirIfDelayDl`, per NRCellDU, 0.1 ms. The spec formula is per ROP; over 15 min / 1 h each minute is weighted by its DL TBs, the same weight as the `pm_15m` / `pm_1h` rollup of both counters, so the KPI equals the sum of the two rolled-up delays. Minutes without TBs (outage, no traffic) drop out; a period without TBs is NULL. Not 6.3.1.1 DLLat_gNBDU (`DRB.RlcSduLatencyDl`, not produced). | Σ ((Rlc + AirIf) × TB) / Σ TB | `terms` |
| K3 | `integrated_dl_delay` = DLDelay_NR_SNw (6.3.1.2.1) = DLDelay_gNBCUUP_SNw (6.3.1.4.2) + DLDelay_gNBDU_SNw (6.3.1.3.2), 0.1 ms, with the **gNB as the sub-network** (its CU-UP and its cells; view `kpi_gnb_*`). Weights W: CU-UP part, the DL PDCP SDUs (`VS.PdcpSduNbrDl`, the spec's option "number of DL user data packets in gNB-CU-UP"); DU part, the DL TBs of each cell and minute (the spec allows "any other types of weight defined by the consumer"). `DRB.PdcpF1Delay` is not produced and taken as 0, as the spec does for a non-split gNB (6.3.1.4.1 e). NULL when the period has no SDUs or no TBs. A network-wide value is the same formula over all gNBs. | Σ (PdcpDelay × SDU) / Σ SDU + Σ ((Rlc + AirIf) × TB) / Σ TB | `terms`, `level: gnb` |
| K4 | `high_load_ratio` = PrbHighLoadRatio (6.4.10), per NRCellDU, a ratio 0–1 (spec: "Real, percentage, 0-1", RATIO) = samples of `RRU.PrbTotDlDist` ≥ PRBTH1 / samples ≥ PRBTH2, summed over the period. The thresholds are operator specific; here PRBTH1 = 80 % (high load) and PRBTH2 = 10 % (effective samples), both bin edges of the 10 % bins. Outage minutes carry no samples and drop out; a period with no sample ≥ PRBTH2 (whole outage, or near idle) is NULL. A sleeping cell (5 % idle floor) is usually 0, not NULL: its one-second samples jitter around 5 % (engine `prb_second_sd`), so a few seconds per hour reach the [10, 20) bin. | Σ bins[8..9] / Σ bins[1..9] | `bin_share` (`num_min_pct` 80, `den_min_pct` 10) |
| K5 | Deviation shared by K1–K4: the spec types delays and EE as integers; the views return unrounded decimals so they can be checked against hand calculations to 1e-9. | — | — |
| K6 | `kpi_gnb_15m` / `kpi_gnb_1h` hold the level-gnb KPIs (`integrated_dl_delay`, `data_energy_efficiency`), one row per gNB and period, with the ROP counts per class (`du_rops`, `cu_rops`, `cuup_rops`, `pee_rops`). | `sim/tools/gen_sql.py` | `level` |

## Vendor counters (Phase 3)

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| V1 | `VS.PdcpSduNbrDl` is a vendor counter used only as the weight of the `DRB.PdcpSduDelayDl` rollup (SDU-weighted mean); it is not a 3GPP measurement. | `weighted_avg` | `pm.vendor_ext` |
| V2 | `VS.RACH.PreambleACellCnt`, `VS.RACH.PreambleBCellCnt`, `VS.RACH.PreambleDedCellCnt` (NRCellDU) are vendor raw preamble counts per ROP behind the integer per-second means of TS 28.552 5.1.1.20.1 (C30). | sum | `pm.vendor_ext` |

## Control actions: energy-saving sleep (Phase 4)

| # | Assumption | Formula / rule | Config |
|---|---|---|---|
| A1 | rApps ask for `cell_sleep` / `cell_wake` with `control` records on `rapp.action.v1` (key = the NRCellDU DN). A paced run (accelerated or realtime; not backfill) reads them from the earliest offset with a consumer of its own, keeping only `control` records of its `run_id` that pass the schema. A request that arrives while ROP k is pending is decided at ROP k, the first ROP not yet published (the effective ROP). An applied request changes the cell from ROP k on: the run computes the day again with the new sleep spans and continues at ROP k. ROPs already published never change. Requests seen at the same ROP are decided in a fixed order (data_time, target_dn, action_type, action_id), not in arrival order. | `sim/run.py::run_simulation`, `sim/actions/sources.py` | `actions.enabled` |
| A2 | Decision checks, in order: a repeated `action_id` is ignored (no result); `unknown_cell` (target_dn is not an NRCellDU of the run, or cell_id / gnb_id do not match it); `too_late` (data_time more than `max_age_rops` ROPs before the effective ROP); `already_asleep` / `not_asleep`; `rate_limited` (the cell's sleep state changed less than `min_dwell_rops` ROPs ago; never for an overload wake, a `cell_wake` whose `reason` is in `overload_wake_reasons`, so an overloaded neighbour is always relieved at once); `in_fault` (a `cell_sleep` while an **alarmed** fault lists the cell in `active_faults` in the effective ROP: a type in `alarmed_fault_types`, by default `cell_outage` and `transport_bottleneck` on its gNB, the faults an operator sees as alarms). A `cell_wake` is never rejected for a fault. Every decision gets one `control_result` (producer `sim`, same `action_id`, the request's `reason` repeated), published before ROP k. `in_fault` is the only reason that depends on the faults, and only on alarmed ones: a fault without an alarm (`sleeping_cell`, `interference_spike`, `gradual_degradation`) never changes a decision, so no control result reveals it. (Until the version after the energy-saving blind run, every fault type gave `in_fault`.) rApps must not use control results as detector input. The simulator allows sleep on any carrier; which cells may sleep is the rApp's policy. | `sim/actions/handler.py` | `actions.max_age_rops` (15), `actions.min_dwell_rops` (15), `actions.overload_wake_reasons` ([`neighbour_load_high`]), `actions.alarmed_fault_types` ([`cell_outage`, `transport_bottleneck`]) |
| A3 | Precedence while a cell sleeps (option (a): every label is kept, the effect follows the rule below, and scoring ignores the cell's sleep minutes). `cell_outage` > sleep: the outage applies in full (availability 0, outage spillover E3, the DRB-release and re-establishment burst of C27 from the UEs of the minute before, which are 0 while asleep), and when the outage ends while the sleep is still in force the cell goes back to sleep without a new request; a `cell_wake` during the outage is applied and the cell returns to service when the outage ends. `sleeping_cell`: no visible effect (the cell is already silent; its load is absorbed as A4). `interference_spike` and `gradual_degradation`: no effect while the cell transmits nothing; a degradation keeps drifting with time, so the cell wakes with the drop of that minute. `transport_bottleneck`: the cap still applies to the gNB's cells in service. The sleeping-cell scorer does not score sleep minutes: a fault asleep in every minute is not counted, a partly asleep fault starts at its first awake minute, and an alert raised while the cell sleeps is ignored. | `DayFaults.es_sleep`, `scoring/sleeping_cell.py` | — |
| A4 | A sleeping cell's offered DL load is handed to its same-carrier neighbours (for n78: n78 neighbours only) exactly as outage spillover (E3): each eligible neighbour (not in outage, sleep or a sleeping_cell fault) is asked for an equal part of `es_absorb_share` × the load and takes at most its headroom; requests from outages and sleeps share a neighbour's headroom pro-rata. The rest is lost. Active UEs and UL move in the same proportion. The handover at sleep start and wake is not modelled as signalling (no attempts, no failures, no re-establishments): the load moves in the minute the sleep starts. | `sim/faults/traffic.py::apply_faults` | `actions.es_absorb_share` (1.0) |
| A5 | While asleep the cell transmits nothing: every radio counter 0, `RRU.PrbAvailDl/Ul` = 0 (as C22), no PRB samples; it adds no interference to its neighbours (R2) and is no handover or re-establishment target (C27, C28). It stays available: `CellAvailNRCellDU` = 100 (TS 28.552 5.1.4.1.4 counts unavailability from faults, not an energy-saving state the network chose). Its radio unit draws sleep power (P1). | `sim/engine/day.py`, `sim/engine/model.py` | `carriers.*.power_model_w.sleep` |
| A6 | `VS.EsSleepTime` (NRCellDU, s): seconds of the ROP in energy-saving sleep. Sleep starts and ends on ROP boundaries, so it is 60 or absent: it is reported only when above 0, so a run without sleep has no such key and its records are unchanged. Rollup: sum. | `RecordBuilder.day` | `pm.vendor_ext` |
| A7 | Random streams: traffic, faults, events and the integer UEs (day streams, L7) of a day are computed once and do not depend on actions. The engine streams run across days; each computation of a day starts them from their state at the start of the day and leaves them where a day without sleep leaves them. So a day after the last sleep minute is bit-identical to the run without actions, and before the effective ROP nothing changes; from the effective ROP on, the cells whose input changed (the sleeping cell, the neighbours that absorb, and through interference their neighbours) follow a different random path. A day that starts with a cell already asleep is first computed without sleep, for the end state of the streams only. | `DayPipeline.day` | — |
| A8 | Replay: a run's action log is its `control_result` records (JSON lines). `python -m sim.run ... --actions LOG` applies every applied request again at its `effective_rop` through the same checks; the PM records are bit-identical to the run that wrote the log (tests/test_actions.py), and a request that is rejected on replay fails the run (wrong config, seed or start). Rejected results need no replay: they changed nothing. | `ReplaySource` | — |

## Calibration

Target (schema 2.1): a spread of loads, not every cell at the same level. At the weekday busy
hour, most cells use 40–80% of their PRBs and about 10% of cells are hot (above 90%).

Method: `load_scale` of each group was fitted so the **median** cell of the group sits at 52%
weekday busy-hour PRB, using the real engine with the per-cell offsets (L6, R11) and seed 42.
Busy-hour PRB per cell = the highest of its 24 local-hour means of DL PRB%, averaged over the
weekdays 2026-01-05 to 2026-01-09. Reproduce with:

    uv run python -m sim.calibrate --config config/scenario-1.v2.json --days 5 [--cells]

Result over the 150 cells (seed 42):

| measure | value |
|---|---|
| busy-hour PRB p10 / p50 / p90 | 35% / 52% / 96% |
| cells at 40–80% | 57% (86) |
| cells at 80–90% | 7% (10) |
| cells above 90% (hot) | 12.7% (19) |
| cells below 40% | 23% (35) |

| group | carrier | persona | load_scale | busy hour (local) | median / max busy-hour PRB | hot cells |
|---|---|---|---|---|---|---|
| dt-business | n78 | business | 0.727 | 10:00 (also 14:00) | 52% / 100% | 1 of 30 |
| dt-station | n78 | transport_hub | 0.272 | 08:00 / 17:00 | 52% / 77% | 0 of 12 |
| dt-stadium | n78 | stadium | 0.466 | flat 08:00–19:00 | 52% / 100% | 2 of 8 |
| sb-residential | n78 | residential | 0.352 | 20:00 | 52% / 100% | 5 of 35 |
| sb-coverage | n28 | residential | 0.098 | 20:00 | 52% / 100% | 1 of 10 |
| sb-business | n78 | business | 0.595 | 10:00 (also 14:00) | 52% / 100% | 2 of 5 |
| rr-rural | n28 | rural | 0.174 | 18:00–19:00 | 52% / 100% | 4 of 30 |
| rr-highway | n78 | transport_hub | 0.314 | 08:00 / 17:00 | 52% / 100% | 2 of 10 |
| rr-village | n28 | residential | 0.056 | 20:00 | 52% / 100% | 2 of 10 |

Why the median is 52% and not higher: the spread comes mostly from the 3 dB SINR offset (R11),
because capacity depends steeply on SINR (spectral efficiency and rank both fall). With the
offset alone, 13% of cells are hot at a 55% median. The SINR tail keeps the hot share at 12–17%
for any median from 48% to 55%, so the targets "most cells 40–80%" and "about 10% hot" cannot
both be met exactly with sd 3 dB. 52% is the compromise: 57% of cells in 40–80% and 12.7% hot.
For comparison, sd 2 dB with a 55% median gives 73% in 40–80% and 8.7% hot.

Hot cells are mostly cells with a large negative SINR offset (−4 to −11 dB) or a high load
multiplier (1.4–1.7). Individual minutes can reach 100% because of the noise; the cap handles them.

### Calibration: night floor

Why: with integer active UEs (L7, τ = 20 s) a healthy cell is silent (0 UEs, 0 RRC attempts) only
when its mean λ is near 1 or below. With the schema 2.3 night values, rural cells never went below
about 1.1 mean active UEs at 02:00–05:00 and business cells never went below about 8. So silent
streaks of 5 minutes or more never happened on healthy cells, and a sleeping-cell detector would
have nothing to tell apart from a fault. τ stays at 20 s (realistic active-burst length); the
night floor (T3a) is the calibrated quantity.

Targets (healthy silent streaks ≥ 5 min per 1,000 cell-days, mostly 02:00–04:00 local):

| persona | target |
|---|---|
| rural | common: tens to hundreds |
| residential | occasional |
| business | rare but not zero |
| transport_hub, stadium | unchanged (no silent streaks) |

Method: scale local hours 01–05 of the persona's profile by f, run the traffic model and the
integer-UE sampler for 14 days on that persona's cells (no faults or events, seed 42), and count
silent minutes and streaks. Reproduce with:

    uv run python -m sim.tools.calibrate_night_floor --persona rural --scale 1 0.5   # any factors
    uv run python -m sim.tools.calibrate_night_floor                                  # current config

f is relative to the schema 2.3 values (the "f = 1" rows); the chosen rows (**bold**) are the
values in the config now. λ = mean active UEs 02:00–05:00; "at night" = streaks starting
02:00–05:00.

| persona | f | hours 01–05 | λ | silent cell-min | streaks / 1,000 cell-days | at night | longest |
|---|---|---|---|---|---|---|---|
| rural | 1.0 | .12 .10 .10 .10 .15 | 1.14 | 0.29% | 0 | 0 | 4 min |
| rural | 0.6 | .072 .06 .06 .06 .09 | 0.68 | 1.32% | 19 | 17 | 7 min |
| **rural** | **0.5** | **.06 .05 .05 .05 .075** | **0.57** | **1.99%** | **86** | **69** | **11 min** |
| rural | 0.4 | .048 .04 .04 .04 .06 | 0.45 | 3.01% | 288 | 252 | 9 min |
| rural | 0.25 | .03 .025 .025 .025 .0375 | 0.28 | 5.69% | 1,891 | 1,583 | 13 min |
| residential | 1.0 | .15 .10 .08 .08 .10 | 5.79 | 0.016% | 0 | 0 | 2 min |
| residential | 0.5 | .075 .05 .04 .04 .05 | 2.90 | 0.24% | 1.3 | 1.3 | 5 min |
| **residential** | **0.4** | **.06 .04 .032 .032 .04** | **2.32** | **0.43%** | **10** | **10** | **5 min** |
| residential | 0.35 | .0525 .035 .028 .028 .035 | 2.03 | 0.59% | 27 | 23 | 8 min |
| residential | 0.3 | .045 .03 .024 .024 .03 | 1.74 | 0.81% | 65 | 56 | 8 min |
| residential | 0.2 | .03 .02 .016 .016 .02 | 1.16 | 1.58% | 327 | 287 | 11 min |
| business | 1.0 | .06 .05 .05 .05 .08 | 8.49 | 0 | 0 | 0 | 0 |
| business | 0.5 | .03 .025 .025 .025 .04 | 4.25 | 0.011% | 0 | 0 | 2 min |
| business | 0.3 | .018 .015 .015 .015 .024 | 2.55 | 0.099% | 0 | 0 | 3 min |
| **business** | **0.2** | **.012 .01 .01 .01 .016** | **1.70** | **0.34%** | **2.0** | **2.0** | **5 min** |
| business | 0.1 | .006 .005 .005 .005 .008 | 0.85 | 1.46% | 247 | 200 | 11 min |
| transport_hub | 1.0 | .05 .04 .04 .08 .25 | 5.94 | 0 | 0 | 0 | 0 |
| stadium | 1.0 | .04 .03 .03 .03 .04 | 38.3 | 0 | 0 | 0 | 0 |

Result of the full 90-day run `p4-90d` (seed 42, faults and events on; healthy = 0 active UEs,
0 RRC attempts, 100% availability and no active fault or event on the cell):

| persona | silent cell-min | streaks ≥ 5 min | per 1,000 cell-days | starting 02:00–05:00 | longest |
|---|---|---|---|---|---|
| rural | 2.01% | 227 | 84.1 | 205 | 11 min |
| residential | 0.43% | 49 | 9.9 | 47 | 8 min |
| business | 0.35% | 19 | 6.0 | 16 | 7 min |
| transport_hub | 0.00% (8 min) | 0 | 0 | 0 | 1 min |
| stadium | 0 | 0 | 0 | 0 | 0 |

Business streaks happen only on weekend and holiday nights (`weekend_factor` 0.35 lowers λ to
about 0.6); on weekdays there are none. The 14-day sweep had only 4 weekend days and found one
business streak, too few to estimate business: its 2.0 is a noisy estimate, the 90-day run gives
6.0 (19 streaks). No healthy silence lasts a whole 15-minute bucket, so NULL 15-minute KPIs still
come from faults only.

Busy-hour calibration (above) is unaffected: hours 06–00 are unchanged. Night PRB, volume and
energy fall with the floors. Side effect: through C3 the night RRC connected/active ratio rises a
little, because the shape term 1 − profile/max grows (rural from about 0.88 to 0.94).

### Calibration: Little's law

Little's law (L8) changes the number of active UEs, not the offered load, so the targets above
were not refitted; they were checked against the v0.2.0 values (seed 42) with tolerances set
before the build (busy-hour retainability and RRC setup failure added after review). Reproduce with
`python -m sim.calibrate --days 5` and `python -m sim.tools.calibrate_night_floor --days 56`,
with `engine.active_ues` set to each mode. Busy hour = each cell's busy hour (as above), weekday
minutes; per persona the cells' busy-hour minutes are pooled.

| target | tolerance | traffic (v0.2.0) | littles_law |
|---|---|---|---|
| busy-hour PRB p10 / p50 / p90 | ±2 pp | 35.0 / 52.0 / 96.3% | 35.0 / 52.0 / 96.3% |
| hot cells (> 90%) / cells at 40–80% | ±2 / ±3 pp | 12.7% / 57.3% | 12.7% / 57.3% |
| busy-hour UE throughput median: business / residential / rural / stadium / transport_hub | ±5% | 448 / 104 / 21.1 / 136 / 183 Mbps | same to 0.01 Mbps |
| busy-hour abnormal DRB releases per session-minute (TS 28.554 6.5.2, `DRB.RelActNbr` / `DRB.SessionTime` × 60, 10⁻³): business / residential / rural / stadium / transport_hub | ±10% (relative) | 6.23 / 7.04 / 17.08 / 11.63 / 10.05 | 6.29 / 7.20 / 17.71 / 12.72 / 10.90 (+1.0 / +2.3 / +3.7 / +9.4 / +8.4%) |
| busy-hour DRB retainability, % of established DRBs not released abnormally (100 × (1 − `DRB.RelActNbr` / `DRB.EstabSucc`)): same order | reported, no tolerance | 99.30 / 99.47 / 98.45 / 98.22 / 98.78% | 99.23 / 99.39 / 98.16 / 97.82 / 98.58% (−0.07 / −0.08 / −0.29 / −0.40 / −0.20 pp) |
| RRC setup failure rate | ±5% | 0.00737 | 0.00737 |
| silent cell-minutes (56 days): business / residential / rural | ±10% | 0.378 / 0.429 / 2.008% | identical |
| silent streaks ≥ 5 min per 1,000 cell-days (56 days), all day / starting 02:00–05:00 | ±10% | 6.1 / 10.1 / 82.1; 4.6 / 9.7 / 72.6 | identical |

Every target is within its tolerance. Night silence is identical because at night ρ < ρ_ref, so
s = 1 and the integer UEs are the v0.2.0 draws. The tolerance is on the TS 28.554 6.5.2 rate
(abnormal releases per session-minute), relative to v0.2.0. The percentage form is the one
operators usually quote; TS 28.554 defines the rate, so the percentage is reported for reading,
computed from `DRB.EstabSucc` (unchanged by L8: established DRBs follow the arrivals). A +9.4%
rate is −0.40 pp of retained DRBs (stadium). The rate moves although the abnormal-release
hazard per session second is unchanged in every minute: the minutes that stretch are mostly the
overloaded minutes of hot, low-SINR cells, whose hazard is 2–4 times the average, and the stretch
gives them more session time. That weight grows with the cap: with a cap of 1.75 stadium and
transport_hub move +13–14%, with 2 about +17%, with 4 (ρ_ref 0) up to +44%. The cap of 1.5 is the
largest that keeps every persona within ±10%.

Absolute counts, busy hour, p50 / p90 per cell (v0.2.0 → v0.3.0):

| persona | `DRB.MeanActiveUeDl` | `RRC.ConnMean` |
|---|---|---|
| business | 197 / 278 → 202 / 325 | 395 / 564 → 405 / 671 |
| residential | 63 / 110 → 64 / 130 | 191 / 339 → 195 / 387 |
| rural | 9.2 / 12 → 9.5 / 16 | 23 / 31 → 24 / 41 |
| stadium | 154 / 198 → 174 / 229 | 232 / 293 → 259 / 345 |
| transport_hub | 105 / 132 → 109 / 152 | 195 / 246 → 202 / 284 |

Realism. RRC-connected users per cell have no 3GPP limit; vendor limits are product-specific,
commonly quoted around 1,200 per cell, and capacity calculators assume 10–30% of subscribers
connected at the busy hour. Busy-hour p90 of at most 671 per cell is inside that range (the first
build, with ρ_ref 0 and a cap of 4, reached 1,891 for business). `DRB.MeanActiveUeDl` is
different: TS 28.552 5.1.1.23.1 aggregates TS 38.314 4.2.1.3.2, the mean number of UEs with DL
data in the buffer. Under processor sharing those UEs share the cell, so their number is about
ThpTimeDl / 60 s; the simulator's own throughput counters give a busy-hour median of 0.9 (p90 6–30,
stadium 209 in overload), while `DRB.MeanActiveUeDl` reports 10–200. The simulator's active UEs
are users in an active data session (L1, L7), not UEs with buffered data at every instant. This
predates v0.3.0 and is unchanged by L8 (README, known deviations; fix planned for v0.4.0, backlog).

What changes over day 0 of scenario 1: active UEs × 1.056, RRC connected × 1.049, handover attempts
× 1.045, `DRB.SessionTime` × 1.056, abnormal DRB releases 94,719 → 104,018 (+9.8%); 6.7% of
cell-minutes stretch (4.4% at the cap) and 2.3% abandon; RRC attempts and DL PRB within 0.1%.

## Not modelled

Each item below is either not modelled or modelled only in part. Where useful, the backlog
(`docs/backlog.md`) has a follow-up.

- **Scheduling:** slot-level scheduling. The engine is statistical: it produces per-minute
  averages.
- **Sub-counters:** the QoS, S-NSSAI, cause and MCS (`.X`) sub-counters. Only the totals under
  the base names are reported.
- **PDCP packet drops:** a CU-UP under a heavy transport cap keeps its delay at the limit
  (U1), but no packets are dropped.
- **Missing counters:**
  - `DRB.PdcpF1Delay`: taken as 0 in `integrated_dl_delay` (K3).
  - `DRB.RlcSduLatencyDl` (28.554 6.3.1.1): not produced.
  - The split-gNB F1-U / Xn-U / X2-U volumes behind the split form of energy efficiency (K1).
- **Active UEs:** they come from the traffic model only, so they don't grow when a fault slows
  the cell (backlog: Little's law).
- **UL power:** UL load does not change radio-unit power (P1).
- **5G Core counters:** `pm.phase_v2_core` is disabled until asked.
