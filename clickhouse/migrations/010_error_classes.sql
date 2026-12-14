-- Error-table safety: attribute each pm_kafka_errors row to a run and classify it.
--   run_id      run_id field of the payload ('' when the payload is not JSON or has none)
--   error_class 'server': the message may be fine, ClickHouse failed while reading its block
--               (memory limit, timeout, network). Re-ingest with `make replay-errors`.
--               'parse': the message itself could not be parsed or failed the record checks.
-- Both are MATERIALIZED, so rows written before this migration are classified on read.
ALTER TABLE default.pm_kafka_errors
    ADD COLUMN IF NOT EXISTS run_id String MATERIALIZED JSONExtractString(raw, 'run_id');

ALTER TABLE default.pm_kafka_errors
    ADD COLUMN IF NOT EXISTS error_class LowCardinality(String) MATERIALIZED
        if(match(error, '(?i)memory limit|MEMORY_LIMIT_EXCEEDED|timeout|timed out|TIMEOUT_EXCEEDED|NETWORK_ERROR|SOCKET_TIMEOUT|TOO_MANY_SIMULTANEOUS_QUERIES|Cannot allocate'),
           'server', 'parse');

-- Error counts per run and topic, split into parse and server errors.
CREATE OR REPLACE VIEW default.pm_kafka_error_counts AS
SELECT
    run_id,
    kafka_topic,
    countIf(error_class = 'parse')  AS parse_errors,
    countIf(error_class = 'server') AS server_errors,
    count()                         AS total_errors,
    min(received_at)                AS first_error,
    max(received_at)                AS last_error,
    substring(anyIf(error, error_class = 'parse'), 1, 200)  AS sample_parse_error,
    substring(anyIf(error, error_class = 'server'), 1, 200) AS sample_server_error
FROM default.pm_kafka_errors
GROUP BY run_id, kafka_topic;
