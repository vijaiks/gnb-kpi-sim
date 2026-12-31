# Faults, scenario events and labels

Faults are configured under `faults` in `config/scenario-1.v2.json`:

- **Random faults:** a rate per cell (or per gNB) per day for each type: `cell_outage`,
  `sleeping_cell`, `interference_spike`, `gradual_degradation` and `transport_bottleneck`.
- **Scheduled faults:** `faults.scheduled[]`, with a local start time and a duration. Scenario 1
  has `f-001`, an outage of gnb1002-c017 on 2026-01-15 at 02:00 for 90 min, and `f-002`, a
  transport bottleneck on gNB 1001 on 2026-01-22 at 08:00 for 60 min.

Random faults are drawn from the seed per day and target, so the same seed and config give the
same faults in backfill, accelerated and realtime runs. Scenario events are configured under
`events`:

- **Stadium match:** Saturdays 18:00–22:00 on the stadium cells, 6× load with 45-minute ramps.
- **Outage spillover:** neighbours absorb up to 70 % of an outage cell's load.

Each fault and event gets one start and one end label on `ran.event.v1`
(`schemas/event-record.schema.json`, key `fault_id`). A fault still running when the run stops
gets `truncated: true` and the real stop time. Each PM record's `active_faults` lists the faults
whose labels cover it, so the labels and the records can be checked against each other
(`fault_label_mismatch`, `make verify-run`). Scenario events are context only and never appear
in `active_faults`.

The model of each fault and event (what changes, in which order, and which records are labelled)
is in [ASSUMPTIONS](../sim/engine/ASSUMPTIONS.md) F1–F7 and E1–E4.

To list a run's faults and check them against the records:

```sql
SELECT fault_id, type, start_time, end_time, truncated, target_dns
FROM default.fault_periods(run_id = 'demo-7d', from = '2026-01-06 08:00:00', to = '2026-01-07 08:00:00');
SELECT problem, count() FROM default.fault_label_mismatch(run_id = 'demo-7d') GROUP BY problem;
```

## Faults during energy-saving sleep

An rApp can put a cell into energy-saving sleep (`cell_sleep` on `rapp.action.v1`; see
[ASSUMPTIONS](../sim/engine/ASSUMPTIONS.md) A1–A8). Sleep is not a fault and has no label. The
simulator refuses to put a cell to sleep while an alarmed fault targets it (`in_fault`;
`actions.alarmed_fault_types`, by default `cell_outage` and `transport_bottleneck`). A fault
without an alarm (`sleeping_cell`, `interference_spike`, `gradual_degradation`) does not stop
the sleep, so the simulator never reveals it. A fault can also start while the cell sleeps. Then every label is kept (`active_faults` and `ran.event.v1` are
unchanged), the effect follows this table, and scoring ignores the cell's sleep minutes:

| Fault starting during sleep | Effect | After the fault |
|---|---|---|
| `cell_outage` | The outage wins: availability 0, outage spillover; no release burst (the sleeping cell has no UEs) | If the sleep is still in force, the cell goes back to sleep without a new request; if a `cell_wake` came during the outage, the cell returns to service |
| `sleeping_cell` | None visible: the cell is already silent and its load is absorbed by its neighbours | Unchanged |
| `interference_spike` | None: the cell transmits nothing | Unchanged |
| `gradual_degradation` | None while asleep; the drift keeps growing with time | The cell wakes with the drop of that minute |
| `transport_bottleneck` | The cap applies to the gNB's other cells | Unchanged |

The sleeping-cell scorer (`scoring/sleeping_cell.py`) reads the sleep spans from the applied
`control_result` records. A fault that sleeps through every minute is not counted, a partly
asleep fault is scored from its first awake minute, and an alert raised during sleep is ignored.

## Fault signatures

What each fault type does to the KPIs in scenario 1, and how hard it is to detect. The
directions are checked against a run without faults in `tests/test_fault_signatures.py`
(outage, sleeping cell, interference, transport) and in the 90-day reference run (all five).

| Fault | KPI signature | Detection difficulty |
|---|---|---|
| Cell outage (e.g. radio unit failure, power loss) | Availability 0 %, all traffic 0; neighbours' load and SINR rise | Easy |
| Sleeping cell, fault (cell keeps broadcasting but serves nobody, e.g. a software hang; not energy-saving sleep) | 100 % available, but 0 active UEs and 0 RRC attempts; neighbours' handover failures rise, and per relation (NRCellRelation, v0.3.0) every handover toward it fails | Hard: looks like a quiet night |
| Interference spike (e.g. external jammer, faulty nearby equipment) | CQI and MCS fall, BLER rises, throughput falls; PRB use and gNB power rise; from v0.3.0 (Little's law) active and connected UEs rise as sessions take longer, and abnormal DRB releases with them | Medium |
| Transport bottleneck (e.g. congested or degraded backhaul) | Every cell of one gNB: throughput and PRB use fall; PDCP delay rises (to its 20 ms limit, from about 1–2 ms); SINR normal; from v0.3.0 active and connected UEs and abnormal DRB releases rise a little | Medium: gNB-wide pattern |
| Gradual degradation (e.g. water in an antenna feeder, an ageing RF component) | SINR worsens a little each day (1.5 dB per day in the simulation; a fault lasts 1–3 days, so up to 4.5 dB); BLER creeps up and throughput falls; recovers when repaired | Hard: no sudden change; needs the cell's own history |

**Active UEs under load (v0.3.0).** With Little's law (`engine.active_ues = "littles_law"`,
ASSUMPTIONS.md L8) a session stays until its data is through, so a cell loaded above 70 % holds
more UEs at once (up to 1.5 times); above 95 % load the excess sessions abandon (lost traffic,
released normally). Measured in the fault windows of `tests/test_fault_signatures.py` (day 0,
seed 42; mean per minute over the target cells, baseline = the same run without faults):

| Fault (target cells) | Counter | v0.2.0 model: baseline → fault | v0.3.0: baseline → fault |
|---|---|---|---|
| Interference spike (1 cell) | `DRB.MeanActiveUeDl` | 70.9 → 70.9 | 70.9 → 105.8 (× 1.49) |
| | `RRC.ConnMean` | 224 → 224 | 224 → 334 |
| | `DRB.RelActNbr` | 0.48 → 1.77 | 0.48 → 2.55 |
| | `RRC.ConnEstabAtt` | 112 → 112 | 112 → 112 |
| | `DRB.UEThpDl` (kbit/s) | 340,364 → 1,823 | 340,175 → 1,220 |
| Transport bottleneck (50 cells) | `DRB.MeanActiveUeDl` | 161 → 161 | 171 → 237 (× 1.38) |
| | `RRC.ConnMean` | 319 → 319 | 338 → 469 |
| | `DRB.RelActNbr` | 1.41 → 1.41 | 1.53 → 2.01 |
| | `RRU.PrbDl` (%) | 50.4 → 33.4 | 50.4 → 32.1 |
| Cell outage, sleeping cell | `DRB.MeanActiveUeDl` | → 0 | → 0 (unchanged) |

RRC attempts (arrivals) do not change; DL PRB, served volume and throughput follow the v0.2.0
model except where sessions abandon. The abnormal releases rise with the session time (same
hazard per second, more seconds at low SINR). Next to a sleeping cell the neighbours hold the
same or slightly fewer UEs: the sleeping cell radiates only its idle channels, so they see less
interference and serve their sessions faster.

**Degradation rate.** The 1.5 dB per day (`faults.random.gradual_degradation.sinr_drift_db_per_day`)
is a simulation setting, chosen so the drift shows within a fault's 1–3 days; it is faster than
most real cases. The configured cap, `sinr_drift_max_db` (9 dB), is not reached with these
durations.

**Sleeping cell vs energy-saving sleep.** A sleeping cell is a fault: the cell still broadcasts,
so phones try to use it and handovers into it fail, but no alarm is raised. Energy-saving sleep
is planned: an rApp switches the cell off on purpose, phones move to the neighbours without
failures, and the action is logged. In the per-relation counters the difference is direct:
handovers toward a sleeping cell are attempted and all fail, while a cell in energy-saving sleep
is no handover target, so its neighbours attempt none. The simulator labels only the first as a fault; the
energy-saving rApp (v0.2.0) uses the second.
