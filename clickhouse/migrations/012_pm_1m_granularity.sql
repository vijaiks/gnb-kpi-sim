-- pm_1m with index_granularity = 512 (default 8192). The sort key is LDN-major, so a time
-- window touches, per LDN, the granules holding its rows in the window plus the granule at the
-- LDN boundary (it spans the whole run, so idx_begin_time cannot skip it). Measured on the
-- 90-day run, 1-day KPI query for 150 cells (300 LDNs, 432,000 rows in the window):
--   8192 rows/granule: 473 granules, 3.87M rows read; 1024: 993 granules, 1.02M rows.
-- 512 gives about 300 x (1440/512 + 2) granules x 512 rows = ~0.74M rows.
-- index_granularity cannot be altered, so the table is rebuilt: create, copy, swap, drop.
-- Kafka ingestion is detached meanwhile (messages wait in Kafka; offsets are only committed
-- after a block is written), so no row reaches the old table during the copy. Do not run while
-- the ClickHouse writer (--output clickhouse) is inserting.
DETACH TABLE IF EXISTS default.pm_kafka;

DROP TABLE IF EXISTS default.pm_1m_new;

CREATE TABLE default.pm_1m_new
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
    ingest_time     DateTime64(3, 'UTC') DEFAULT now64(3),
    INDEX idx_begin_time begin_time TYPE minmax GRANULARITY 1
)
ENGINE = ReplacingMergeTree(ingest_time)
PARTITION BY run_id
ORDER BY (run_id, meas_obj_class, meas_obj_ldn, begin_time)
SETTINGS index_granularity = 512;

INSERT INTO default.pm_1m_new SELECT * FROM default.pm_1m;

EXCHANGE TABLES default.pm_1m AND default.pm_1m_new;

DROP TABLE default.pm_1m_new;

ATTACH TABLE IF NOT EXISTS default.pm_kafka;
