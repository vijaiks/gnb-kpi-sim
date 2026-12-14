-- Run lifecycle events (sim.run.v1, key run_id; schemas/run-event.schema.json) -> sim_runs.
CREATE TABLE IF NOT EXISTS default.sim_run_kafka (raw String)
ENGINE = Kafka(kafka_ran,
    kafka_topic_list = 'sim.run.v1',
    kafka_group_name = 'clickhouse-sim-run',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 1,
    kafka_handle_error_mode = 'stream');

CREATE MATERIALIZED VIEW IF NOT EXISTS default.sim_run_kafka_mv TO default.sim_runs AS
SELECT
    JSONExtractString(raw, 'run_id')         AS run_id,
    JSONExtractString(raw, 'status')         AS status,
    JSONExtractUInt(raw, 'seed')             AS seed,
    JSONExtractString(raw, 'config_hash')    AS config_hash,
    JSONExtractString(raw, 'schema_version') AS schema_version,
    JSONExtractString(raw, 'scenario_id')    AS scenario_id,
    JSONExtractString(raw, 'mode')           AS mode,
    JSONExtractString(raw, 'speed')          AS speed,
    parseDateTime64BestEffort(JSONExtractString(raw, 'start_utc'), 0, 'UTC')  AS start_utc,
    JSONExtractUInt(raw, 'days')             AS days,
    JSONExtractUInt(raw, 'rops')             AS rops,
    JSONExtractUInt(raw, 'rows')             AS rows,
    parseDateTime64BestEffort(JSONExtractString(raw, 'event_time'), 3, 'UTC') AS event_time
FROM default.sim_run_kafka
WHERE length(_error) = 0 AND JSONExtractString(raw, 'run_id') != '';

-- The subquery renames the payload to msg: an output alias `raw` would otherwise shadow the
-- payload column in WHERE (and every good event would be logged as an error).
CREATE MATERIALIZED VIEW IF NOT EXISTS default.sim_run_kafka_err_mv TO default.pm_kafka_errors AS
SELECT 'kafka' AS stage, kafka_topic, kafka_partition, kafka_offset, error,
       if(length(error) > 0, raw_message, msg) AS raw
FROM (
    SELECT raw AS msg, _topic AS kafka_topic, _partition AS kafka_partition,
           _offset AS kafka_offset, _error AS error, _raw_message AS raw_message
    FROM default.sim_run_kafka)
WHERE length(error) > 0 OR JSONExtractString(msg, 'run_id') = '';
