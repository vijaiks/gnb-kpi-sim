-- Topology of each run (ran.topology.v1, key DN; schemas/topology-record.schema.json): one row
-- per managed object (NRCellDU, NRCellCU, GNBCUUPFunction, PEE) with the cell's group,
-- persona, carrier and neighbours. The data API serves cells, gNBs and neighbours from here
-- (Phase 4), so rApps never need the simulator's config.
-- ReplacingMergeTree on (run_id, meas_obj_class, dn) with version published_at: the topology
-- published again (a restart, a replay of the topic) collapses to one row per object.
-- The topic is compacted by DN, so it keeps only the latest run's record per object; this table
-- keeps every run whose topology was read while it was still in the topic.
-- topology_ingest is a Null table like ran_events_ingest: inserting fires the parser below, so
-- it can be tested without Kafka (tests/integration). 017_kafka_topology.sql feeds it.
CREATE TABLE IF NOT EXISTS default.topology
(
    run_id             LowCardinality(String),
    dn                 String,
    meas_obj_class     LowCardinality(String),
    gnb_id             UInt32,
    cell_id            String,
    cell_group         LowCardinality(String),
    persona            LowCardinality(String),
    carrier            LowCardinality(String),
    neighbour_cell_ids Array(String),
    neighbour_dns      Array(String),
    config_hash        String,
    scenario_id        LowCardinality(String),
    published_at       DateTime64(3, 'UTC'),
    ingest_time        DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(published_at)
ORDER BY (run_id, meas_obj_class, dn);

CREATE TABLE IF NOT EXISTS default.topology_ingest
(
    raw             String,
    kafka_topic     String DEFAULT '',
    kafka_partition UInt64 DEFAULT 0,
    kafka_offset    UInt64 DEFAULT 0
)
ENGINE = Null;

-- gNB-level objects have cell_id, cell_group, persona and carrier null: they become ''.
CREATE MATERIALIZED VIEW IF NOT EXISTS default.topology_ingest_mv TO default.topology AS
SELECT
    JSONExtractString(raw, 'run_id')                                 AS run_id,
    JSONExtractString(raw, 'dn')                                     AS dn,
    JSONExtractString(raw, 'meas_obj_class')                         AS meas_obj_class,
    JSONExtractUInt(raw, 'gnb_id')                                   AS gnb_id,
    JSONExtractString(raw, 'cell_id')                                AS cell_id,
    JSONExtractString(raw, 'cell_group')                             AS cell_group,
    JSONExtractString(raw, 'persona')                                AS persona,
    JSONExtractString(raw, 'carrier')                                AS carrier,
    JSONExtract(raw, 'neighbour_cell_ids', 'Array(String)')          AS neighbour_cell_ids,
    JSONExtract(raw, 'neighbour_dns', 'Array(String)')               AS neighbour_dns,
    JSONExtractString(raw, 'config_hash')                            AS config_hash,
    JSONExtractString(raw, 'scenario_id')                            AS scenario_id,
    parseDateTime64BestEffort(JSONExtractString(raw, 'published_at'), 3, 'UTC') AS published_at
FROM default.topology_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'run_id') != ''
  AND JSONExtractString(raw, 'dn') != ''
  AND JSONExtractString(raw, 'meas_obj_class') IN ('NRCellDU', 'NRCellCU', 'GNBCUUPFunction', 'PEE')
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.topology_ingest_bad_mv TO default.pm_kafka_errors AS
SELECT
    'parse'         AS stage,
    kafka_topic,
    kafka_partition,
    kafka_offset,
    'not a valid topology record (needs run_id, dn, meas_obj_class, published_at)' AS error,
    raw
FROM default.topology_ingest
WHERE NOT (
        isValidJSON(raw)
    AND JSONExtractString(raw, 'run_id') != ''
    AND JSONExtractString(raw, 'dn') != ''
    AND JSONExtractString(raw, 'meas_obj_class') IN ('NRCellDU', 'NRCellCU', 'GNBCUUPFunction', 'PEE')
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL
);
