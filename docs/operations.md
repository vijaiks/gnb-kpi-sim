# Operations: dead letters, replay and troubleshooting

For a dev or e2e cluster built with `make up-dev`. All commands are in
[commands.md](commands.md).

## Dead-letter table and replay

`pm_1m` is fed by a ClickHouse Kafka engine table with `kafka_handle_error_mode = 'stream'`: a message
that cannot be read lands in `pm_kafka_errors` (with topic, partition, offset, error and the raw
payload) instead of stopping the consumer. This also applies to transient errors: if a block fails
with `MEMORY_LIMIT_EXCEEDED`, its valid messages go to `pm_kafka_errors` and their offsets are
committed. `make pipeline-check` reports the error count; `make replay-errors` re-ingests the
`ran.pm.v1` rows (duplicates collapse in `pm_1m`, a ReplacingMergeTree) and removes them from the
table. Messages that really are malformed fail again and stay listed.
`default.pm_kafka_error_counts` splits the errors per run into `parse_errors` (bad data) and
`server_errors` (memory limit, timeout: the message may be fine). `make verify-run` fails when the
run has any error rows; `make replay-errors` re-ingests only the server-class ones.

## Migrations and the KPI input columns

`make migrate` applies the hand-written migrations in filename order, then the generated ones
(006 rollups and relation views, 007 KPI columns and views, from `make gen-sql`). The generated
files therefore always see the final `pm_1m`; they are re-applied whenever their content changes.

Migration 007 adds one column per counter that a cell or gNB KPI reads (`kpi__RRC_ConnEstabAtt`,
`kpi__RRU_PrbTotDlDist`, ...: 34 in scenario 1), `MATERIALIZED` from the counter maps and
compressed with ZSTD. The KPI views read those columns instead of the whole `counters`, `dists`
and `vendor_ext` maps. Rows inserted after the migration store them. Older parts compute them
from the maps on every read: the results are the same, but slower than before the migration.
So after `make migrate` on a cluster with existing runs, run:

    make materialize-kpi-columns            # every run that lacks them; or RUN_ID=...

It rewrites only the runs (partitions) that lack a column, one mutation per run, and is a no-op
when nothing is left. Measured on the 90-day run `p4-90d-s43` in dev (39.7 M rows): about 70 s,
and `pm_1m` grows by 13.6 % (6.8 → 7.8 GiB). `kpi_15m` over 90 days, all 150 cells:

| | data read | time |
|---|---|---|
| map-reading views (before) | 19.08 GiB | 34 s (one run) |
| column views, columns not yet stored | 19.08 GiB | 53–56 s |
| column views, columns stored | 12.46 GiB | 6.3–7.2 s |

For one day: 257–263 MiB → 156 MiB; one cell for one day (`kpi_cell_15m`): 2.46 → 1.63 MiB.
Results compared with the map-reading views: `kpi_15m` for one day is byte-identical; `kpi_gnb_1h`
over 7 days differs only in the last digit of 140 values (relative difference ≤ 1.8 × 10⁻¹⁵),
from float summation order, and the new views give the same values on every run.
A column whose counter stops being a KPI input stays on the table, unused, until dropped by hand.
Bucketed Map serialization (`map_serialization_version = 'with_buckets'`, ClickHouse 26.8) was
measured as the alternative on a 7-day copy: it read as much as the plain maps (260 MiB a day;
the maps hold 19–24 keys) and the query took twice as long, so it is not used.

## Troubleshooting

**A run never finishes ingesting after a Kafka broker restart (stuck consumers).**

- **Symptoms.** `make verify-run`, `make drop-run` (wait-ingested) or `make e2e` report a
  consumer group as `stuck` or `unassigned`, for example:

      consumer group clickhouse-sim-run is stuck: lag 1, ClickHouse table sim_run_kafka holds 0 of 1 partitions (repair: make kafka-reattach)

  Other signs: `sim_runs` shows the run as `running` long after the simulator finished, or
  `pm_1m` stops growing.
- **Cause (P5.0 d, measured in dev).** ClickHouse 26.8 destroys a Kafka engine consumer
  without leaving its consumer group (librdkafka `RD_KAFKA_DESTROY_F_NO_CONSUMER_CLOSE`, since
  26.4; [ClickHouse#104305](https://github.com/ClickHouse/ClickHouse/issues/104305), fixed in
  26.12 by its own Kafka client). After a broker restart under load, or a ClickHouse restart,
  the destroyed consumers stay group members until their session ends (45 s by default) and the
  new ones cannot get partitions; the group rebalances again and again, and a table can be left
  with no live consumer for good (`system.kafka_consumers`: rows with an empty `consumer_id`
  that still show their last assignment; text_log `Can't get assignment. Will keep trying.`).
  On 2026-12-29 (`p5b-mem14`) ClickHouse and the broker restarted at 17:01–17:14;
  `pm_kafka` and `sim_run_kafka` kept rebalancing until the manual re-attach at 23:20.
  Reproduced in dev:

  | broker during a run at speed max | session 45 s (default) | session 10 s |
  |---|---|---|
  | restarted (pod deleted, ~5 s down) | no effect | |
  | frozen 3.5 min (SIGSTOP), then resumed | recovered by itself 35 s after | |
  | frozen 70 s, then killed (SIGKILL) | `pm_kafka` flapped for 6 min; `sim_run_kafka` and `ran_event_kafka` without partitions 13 min later, until re-attached | dev, 2 trials: all partitions about 70 s after the kill, stable over the next 7–10 min. `make e2e CHAOS=1`: `pm_kafka` and `sim_run_kafka` held no partitions when the run ended, about a minute after the kill, and were re-attached 37 s later (not left to recover by themselves) |

- **Setting.** Dev runs the consumers with `session_timeout_ms: 10000` and
  `heartbeat_interval_ms: 3000` (`kafka.client` in `deploy/helm/clickhouse/values-dev.yaml`,
  rendered as `<kafka>` in the server config), so a destroyed consumer leaves the group within
  10 s. It shortens the episode; it does not prevent it, so the automatic repair below stays.
- **Automatic repair.** `make wait-ingested` (also inside `make drop-run` and `make e2e`)
  re-attaches a table that stays `stuck` or `unassigned` for 30 s (`REATTACH_AFTER`; at most
  once per table per wait; `REATTACH=0` turns it off). It prints the repair, and records it in
  `default.ingest_repairs` for the run; `make verify-run` and `make pipeline-check` list them:

      INFO  consumer repairs             2 re-attach(es) during this run (ingest_repairs):
              2026-12-30 21:24:40 UTC  wait-ingested sim_run_kafka      unassigned: lag 0, 0 of 1 partitions held
              2026-12-30 21:26:05 UTC  wait-ingested ran_event_kafka    unassigned: lag 0, 0 of 3 partitions held

- **Check.** `make kafka-consumers` shows lag, the topic's partitions and the partitions
  ClickHouse's live consumers hold for each group.
- **Manual repair.** Run `make kafka-reattach` (`RUN_ID=...` records it for that run). It
  re-attaches (`DETACH TABLE` / `ATTACH TABLE`) only the Kafka tables that are `stuck` or
  `unassigned`, waits until they hold every partition again, and is a no-op when nothing is
  wrong. To force particular tables, set
  `TABLES="pm_kafka sim_run_kafka ran_event_kafka topology_kafka rapp_action_kafka"`.
- **After the repair.** Consumption resumes from the committed offsets. A block that was
  written but not committed is read again, and FINAL removes the copies (`pm_1m`, `sim_runs`
  and `ran_events` are ReplacingMergeTree). `make verify-run` stays exact: in the test above,
  881,280 of 881,280 rows, no duplicate keys.
- **Release check.** `make e2e STOP_DEV=1 CHAOS=1` freezes the broker for 70 s and kills it
  during a run, then requires the exact row count and verify-run PASS (run before each release).

**The simulator pod is OOMKilled during a long run or a replay at speed max.**

- **Limit.** The sim container has a 2.5 GiB memory limit (`deploy/helm/sim/values.yaml`,
  `resources.limits.memory`). In v0.2.0 a 14-day run peaked at about 1.4 GiB and a replay of an
  action log at speed max at about 1.5 GiB (1513–1526 MiB for the two energy-saving replays).
  v0.3.0 (relation counters, Little's law) peaks at 1.65 GiB on the 14-day replay of `es-dev2`
  (cgroup `memory.peak`; about 1.56 GiB steady, flat over the 14 days), so the limit went from
  2 GiB to 2.5 GiB. The earlier 1536 MiB limit was too close: a replay was OOMKilled there.
- **Kafka outages.** Until P5.0 d the producer's local queue could hold 1 GiB; with the broker
  frozen for 70 s at speed max the sim was OOMKilled (2026-12-30, dev). The queue is now bounded
  at 256 MiB / 200,000 messages: when it is full the run waits for deliveries instead.
- **Symptoms.** `kubectl -n sim get pods` shows a restart with last state `OOMKilled`.
  `pm_1m` stops growing, and the restarted simulator service marks the run `interrupted`
  (`run_interrupted` on `sim.run.v1`; its log says "left running by the previous simulator
  process", and `make sim-ctl ARGS=status` lists it under `interrupted_runs`). The run is
  incomplete: `make verify-run` fails on it; drop it (`make drop-run`) and start it again.

**A run stays `running` for ever.**

- **Interrupted runs.** The simulator service marks the runs its previous process left
  running as `interrupted` when it starts (sim/output/recovery.py): only runs whose events
  carry its `sim.origin: service` header, i.e. runs it started from v0.3.0 on, and only within
  the 30-day retention of `sim.run.v1`.
- **Other runs** (a backfill Job that was killed, runs from before v0.3.0): drop them with
  `make drop-run RUN_ID=... FORCE=1`. FORCE skips the run-status check only: every consumer
  group must still be at lag 0, and it refuses while the simulator is running that run (or its
  status cannot be read).
