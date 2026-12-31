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

## Troubleshooting

**A run never finishes ingesting after a Kafka broker restart.**

- **Symptoms.** `make verify-run`, `make drop-run` (wait-ingested) or `make e2e` report a
  consumer group as `stuck` or `unassigned`, for example:

      consumer group clickhouse-sim-run is stuck: lag 1, ClickHouse table sim_run_kafka holds 0 of 1 partitions (repair: make kafka-reattach)

  Other signs: `sim_runs` shows the run as `running` long after the simulator finished, or
  `pm_1m` stops growing.
- **Cause.** After a broker restart, a ClickHouse Kafka engine consumer can keep polling with
  no partition assigned. Its lag never falls, so waiting does not help.
- **Check.** `make kafka-consumers` shows lag, the topic's partitions and the partitions
  ClickHouse holds for each group.
- **Repair.** Run `make kafka-reattach`. It re-attaches (`DETACH TABLE` / `ATTACH TABLE`) only
  the Kafka tables that are `stuck` or `unassigned`, waits until every partition is assigned
  again, and is a no-op when nothing is wrong. To force particular tables, set
  `TABLES="pm_kafka sim_run_kafka ran_event_kafka topology_kafka rapp_action_kafka"`.
- **After the repair.** Consumption resumes from the committed offsets. A block that was
  written but not committed is read again, and FINAL removes the copies (`pm_1m`, `sim_runs`
  and `ran_events` are ReplacingMergeTree). Then run `make verify-run RUN_ID=...` again.

**The simulator pod is OOMKilled during a long run or a replay at speed max.**

- **Limit.** The sim container has a 2.5 GiB memory limit (`deploy/helm/sim/values.yaml`,
  `resources.limits.memory`). In v0.2.0 a 14-day run peaked at about 1.4 GiB and a replay of an
  action log at speed max at about 1.5 GiB (1513–1526 MiB for the two energy-saving replays).
  v0.3.0 (relation counters, Little's law) peaks at 1.65 GiB on the 14-day replay of `es-dev2`
  (cgroup `memory.peak`; about 1.56 GiB steady, flat over the 14 days), so the limit went from
  2 GiB to 2.5 GiB. The earlier 1536 MiB limit was too close: a replay was OOMKilled there.
- **Symptoms.** `kubectl -n sim get pods` shows a restart with last state `OOMKilled`; the
  run's `sim_runs` row stays `running` and `pm_1m` stops growing. The run is incomplete: drop it
  (`make drop-run`) and start it again.
