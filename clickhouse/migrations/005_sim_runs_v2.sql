-- Phase 2: sim_runs holds the latest lifecycle state of each run (started / completed / stopped /
-- failed). In Kafka mode it is filled from sim.run.v1 (009_kafka_sim_runs.sql); the direct
-- ClickHouse writer (--output clickhouse) inserts the same columns. The newest event wins.
-- rows/rops of a completed run are what the producer delivered: the done check compares them
-- with pm_1m. Phase 1 rows are regenerable, so the old table is dropped.
DROP TABLE IF EXISTS default.sim_runs;

CREATE TABLE default.sim_runs
(
    run_id         String,
    status         LowCardinality(String),
    seed           UInt64,
    config_hash    String,
    schema_version LowCardinality(String),
    scenario_id    LowCardinality(String),
    mode           LowCardinality(String),
    speed          String,
    start_utc      DateTime64(0, 'UTC'),
    days           UInt32,
    rops           UInt64,
    rows           UInt64,
    event_time     DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(event_time)
ORDER BY run_id;
