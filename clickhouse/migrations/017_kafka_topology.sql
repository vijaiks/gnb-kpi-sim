-- Kafka ingestion of ran.topology.v1 (compacted, key DN) into topology_ingest -> topology.
-- A few hundred records per run, published at run start: one consumer. A new consumer group
-- starts at the earliest offset, so it reads what compaction has kept (the latest run's record
-- per object). Unreadable messages go to pm_kafka_errors (kafka_handle_error_mode = 'stream').
CREATE TABLE IF NOT EXISTS default.topology_kafka (raw String)
ENGINE = Kafka(kafka_ran,
    kafka_topic_list = 'ran.topology.v1',
    kafka_group_name = 'clickhouse-topology',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 1,
    kafka_handle_error_mode = 'stream');

CREATE MATERIALIZED VIEW IF NOT EXISTS default.topology_kafka_mv TO default.topology_ingest AS
SELECT raw, _topic AS kafka_topic, _partition AS kafka_partition, _offset AS kafka_offset
FROM default.topology_kafka
WHERE length(_error) = 0;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.topology_kafka_err_mv TO default.pm_kafka_errors AS
SELECT 'kafka' AS stage, _topic AS kafka_topic, _partition AS kafka_partition,
       _offset AS kafka_offset, _error AS error, _raw_message AS raw
FROM default.topology_kafka
WHERE length(_error) > 0;
