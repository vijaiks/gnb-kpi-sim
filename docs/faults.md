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
