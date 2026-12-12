-- Kafka ingestion of ran.pm.v1 (key meas_obj_ldn, 6 partitions) into pm_ingest -> pm_1m.
-- Broker address: named collection kafka_ran (deploy/helm/clickhouse, values-dev.yaml).
-- Offsets are committed after a block reaches pm_1m: at-least-once, duplicates removed by
-- ReplacingMergeTree. kafka_num_consumers = 6 = partitions (one ClickHouse node).
-- Messages the Kafka engine cannot read go to pm_kafka_errors (kafka_handle_error_mode = 'stream').
CREATE TABLE IF NOT EXISTS default.pm_kafka (raw String)
ENGINE = Kafka(kafka_ran,
    kafka_topic_list = 'ran.pm.v1',
    kafka_group_name = 'clickhouse-pm',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 6,
    kafka_thread_per_consumer = 1,
    kafka_max_block_size = 65536,
    kafka_handle_error_mode = 'stream');

CREATE MATERIALIZED VIEW IF NOT EXISTS default.pm_kafka_mv TO default.pm_ingest AS
SELECT raw, _topic AS kafka_topic, _partition AS kafka_partition, _offset AS kafka_offset
FROM default.pm_kafka
WHERE length(_error) = 0;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.pm_kafka_err_mv TO default.pm_kafka_errors AS
SELECT 'kafka' AS stage, _topic AS kafka_topic, _partition AS kafka_partition,
       _offset AS kafka_offset, _error AS error, _raw_message AS raw
FROM default.pm_kafka
WHERE length(_error) > 0;
