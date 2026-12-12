-- 1-minute PM records (one row per managed object per ROP), written by sim/output/clickhouse.py.
-- counters: scalar 28.552 measurements; dists: distribution measurements (bin counts).
-- One partition per run_id, so a re-run of the same run-id drops and rewrites just that run.
CREATE TABLE IF NOT EXISTS default.pm_1m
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
    active_faults   Array(String)
)
ENGINE = MergeTree
PARTITION BY run_id
ORDER BY (meas_obj_class, meas_obj_ldn, begin_time);
