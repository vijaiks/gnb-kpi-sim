-- Phase 2: pm_1m becomes ReplacingMergeTree(ingest_time) so duplicate deliveries from Kafka
-- (at-least-once: a consumer restart can re-read an uncommitted block) collapse to one row.
-- Dedup key = ORDER BY (run_id, meas_obj_class, meas_obj_ldn, begin_time), i.e.
-- (run_id, meas_obj_ldn, begin_time) since an LDN determines its class. run_id must be in the
-- sort key, not only the partition key: a FINAL query that reads several partitions may merge
-- rows across them, so two runs over the same time range would otherwise replace each other.
-- Readers that must not see not-yet-merged duplicates use FINAL (the rollup and KPI views do).
-- Phase 1 rows are regenerable from (seed, config), so the old table is dropped, not migrated.
DROP TABLE IF EXISTS default.pm_1m;

CREATE TABLE default.pm_1m
(
    begin_time      DateTime64(0, 'UTC'),
    granularity_sec UInt16,
    run_id          LowCardinality(String),
    seed            UInt64,
    gnb_id          UInt32,
    meas_obj_class  LowCardinality(String),
    meas_obj_ldn    String,
    cell_id         String,
    persona         LowCardinality(String),
    suspect         UInt8,
    counters        Map(LowCardinality(String), Float64),
    dists           Map(LowCardinality(String), Array(UInt32)),
    vendor_ext      Map(LowCardinality(String), Float64),
    active_faults   Array(String),
    ingest_time     DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ingest_time)
PARTITION BY run_id
ORDER BY (run_id, meas_obj_class, meas_obj_ldn, begin_time);
