-- ingest_repairs: one row per re-attach of a ClickHouse Kafka engine table (DETACH/ATTACH, by
-- deploy/scripts/kafka-reattach.sh): automatic ones from make wait-ingested (source
-- 'wait-ingested', run_id = the run being waited for) and manual make kafka-reattach (source
-- 'manual', run_id = RUN_ID if given, else ''). The state is the one that triggered it, from
-- deploy/scripts/kafka-consumers.sh. make verify-run and make pipeline-check list the rows of
-- the run, so a repair is never silent. drop-run deletes them with the run.
CREATE TABLE IF NOT EXISTS default.ingest_repairs
(
    event_time        DateTime64(3, 'UTC'),
    run_id            String,
    source            LowCardinality(String),
    kafka_table       LowCardinality(String),
    consumer_group    LowCardinality(String),
    reason            LowCardinality(String),
    lag               UInt64,
    partitions_held   UInt32,
    partitions_total  UInt32,
    note              String
)
ENGINE = MergeTree
ORDER BY (run_id, event_time);
