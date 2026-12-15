-- Kafka ingestion of ran.event.v1 (fault labels and scenario events, key fault_id) into
-- ran_events_ingest -> ran_events. Low volume (a few labels per day): one consumer.
-- Unreadable messages go to pm_kafka_errors (kafka_handle_error_mode = 'stream'), like 008.
CREATE TABLE IF NOT EXISTS default.ran_event_kafka (raw String)
ENGINE = Kafka(kafka_ran,
    kafka_topic_list = 'ran.event.v1',
    kafka_group_name = 'clickhouse-ran-event',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 1,
    kafka_handle_error_mode = 'stream');

CREATE MATERIALIZED VIEW IF NOT EXISTS default.ran_event_kafka_mv TO default.ran_events_ingest AS
SELECT raw, _topic AS kafka_topic, _partition AS kafka_partition, _offset AS kafka_offset
FROM default.ran_event_kafka
WHERE length(_error) = 0;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.ran_event_kafka_err_mv TO default.pm_kafka_errors AS
SELECT 'kafka' AS stage, _topic AS kafka_topic, _partition AS kafka_partition,
       _offset AS kafka_offset, _error AS error, _raw_message AS raw
FROM default.ran_event_kafka
WHERE length(_error) > 0;
