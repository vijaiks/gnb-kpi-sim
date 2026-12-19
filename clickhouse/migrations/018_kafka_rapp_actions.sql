-- Kafka ingestion of rapp.action.v1 (rApp alerts, control requests and the simulator's control
-- results; key target_dn) into rapp_actions_ingest -> rapp_actions. Low volume: one consumer.
-- Unreadable messages go to pm_kafka_errors (kafka_handle_error_mode = 'stream'), like 014.
CREATE TABLE IF NOT EXISTS default.rapp_action_kafka (raw String)
ENGINE = Kafka(kafka_ran,
    kafka_topic_list = 'rapp.action.v1',
    kafka_group_name = 'clickhouse-rapp-action',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 1,
    kafka_handle_error_mode = 'stream');

CREATE MATERIALIZED VIEW IF NOT EXISTS default.rapp_action_kafka_mv TO default.rapp_actions_ingest AS
SELECT raw, _topic AS kafka_topic, _partition AS kafka_partition, _offset AS kafka_offset
FROM default.rapp_action_kafka
WHERE length(_error) = 0;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.rapp_action_kafka_err_mv TO default.pm_kafka_errors AS
SELECT 'kafka' AS stage, _topic AS kafka_topic, _partition AS kafka_partition,
       _offset AS kafka_offset, _error AS error, _raw_message AS raw
FROM default.rapp_action_kafka
WHERE length(_error) > 0;
