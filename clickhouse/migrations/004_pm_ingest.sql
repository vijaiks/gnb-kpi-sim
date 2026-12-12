-- Parsing of raw PM records (schemas/pm-record.schema.json, as published on ran.pm.v1).
-- pm_ingest is a Null table: inserting into it only fires the materialized views below, so the
-- parser can be tested without Kafka (tests/integration). 008_kafka_pm.sql feeds it from Kafka.
-- measurements is split by JSON type: numbers -> counters, arrays (distributions) -> dists.
CREATE TABLE IF NOT EXISTS default.pm_ingest
(
    raw             String,
    kafka_topic     String DEFAULT '',
    kafka_partition UInt64 DEFAULT 0,
    kafka_offset    UInt64 DEFAULT 0
)
ENGINE = Null;

-- Messages that cannot be parsed (here or in the Kafka engine) land here; the done check is 0 rows.
CREATE TABLE IF NOT EXISTS default.pm_kafka_errors
(
    received_at     DateTime64(3, 'UTC') DEFAULT now64(3),
    stage           LowCardinality(String),
    kafka_topic     LowCardinality(String),
    kafka_partition UInt64,
    kafka_offset    UInt64,
    error           String,
    raw             String
)
ENGINE = MergeTree
ORDER BY (kafka_topic, received_at);

CREATE MATERIALIZED VIEW IF NOT EXISTS default.pm_ingest_mv TO default.pm_1m AS
WITH
    JSONExtractKeysAndValuesRaw(raw, 'measurements') AS kv,
    arrayFilter(x -> JSONType(x.2) != 'Array', kv) AS nums,
    arrayFilter(x -> JSONType(x.2) = 'Array', kv) AS arrs,
    JSONExtractKeysAndValues(raw, 'vendor_ext', 'Float64') AS ve
SELECT
    parseDateTime64BestEffort(JSONExtractString(raw, 'begin_time'), 0, 'UTC') AS begin_time,
    JSONExtractUInt(raw, 'granularity_sec')                                   AS granularity_sec,
    JSONExtractString(raw, 'run_id')                                          AS run_id,
    JSONExtractUInt(raw, 'seed')                                              AS seed,
    JSONExtractUInt(raw, 'gnb_id')                                            AS gnb_id,
    JSONExtractString(raw, 'meas_obj_class')                                  AS meas_obj_class,
    JSONExtractString(raw, 'meas_obj_ldn')                                    AS meas_obj_ldn,
    JSONExtractString(raw, 'cell_id')                                         AS cell_id,
    JSONExtractString(raw, 'persona')                                         AS persona,
    toUInt8(JSONExtractBool(raw, 'suspect'))                                  AS suspect,
    mapFromArrays(arrayMap(x -> x.1, nums), arrayMap(x -> JSONExtractFloat(x.2), nums)) AS counters,
    mapFromArrays(arrayMap(x -> x.1, arrs), arrayMap(x -> JSONExtract(x.2, 'Array(UInt32)'), arrs)) AS dists,
    mapFromArrays(arrayMap(x -> x.1, ve), arrayMap(x -> x.2, ve))             AS vendor_ext,
    JSONExtract(raw, 'active_faults', 'Array(String)')                        AS active_faults
FROM default.pm_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'meas_obj_ldn') != ''
  AND JSONExtractString(raw, 'run_id') != ''
  AND JSONType(raw, 'measurements') = 'Object'
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'begin_time'), 0, 'UTC') IS NOT NULL;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.pm_ingest_bad_mv TO default.pm_kafka_errors AS
SELECT
    'parse'         AS stage,
    kafka_topic,
    kafka_partition,
    kafka_offset,
    'not a valid PM record (needs begin_time, run_id, meas_obj_ldn, measurements)' AS error,
    raw
FROM default.pm_ingest
WHERE NOT (
        isValidJSON(raw)
    AND JSONExtractString(raw, 'meas_obj_ldn') != ''
    AND JSONExtractString(raw, 'run_id') != ''
    AND JSONType(raw, 'measurements') = 'Object'
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'begin_time'), 0, 'UTC') IS NOT NULL
);
