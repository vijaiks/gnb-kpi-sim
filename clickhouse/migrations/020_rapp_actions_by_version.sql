-- rapp_actions keyed by rApp and rApp version too: (run_id, rapp_id, rapp_version, action_id,
-- record_type). From rapp.action.v1 schema version 2 the ids include rapp_version as well, so
-- two versions of an rApp replayed on one run keep separate records and can be compared.
-- Records written before keep their ids (computed without the version).
-- The sort key cannot be altered to lead with existing columns, so the table is rebuilt like
-- 012: Kafka ingestion is detached meanwhile (messages wait in Kafka), copy, swap, drop.
DETACH TABLE IF EXISTS default.rapp_action_kafka;

DROP TABLE IF EXISTS default.rapp_actions_new;

CREATE TABLE default.rapp_actions_new
(
    run_id             LowCardinality(String),
    action_id          String,
    record_type        LowCardinality(String),
    action_type        LowCardinality(String),
    rapp_id            LowCardinality(String),
    rapp_version       LowCardinality(String),
    producer           LowCardinality(String),
    target_dn          String,
    cell_id            String,
    gnb_id             UInt32,
    episode_id         String,
    data_time          DateTime64(0, 'UTC'),
    published_at       DateTime64(3, 'UTC'),
    episode_start      Nullable(DateTime64(0, 'UTC')),
    confidence         LowCardinality(String),
    evidence           String,
    recommended_action LowCardinality(String),
    reason             LowCardinality(String),
    status             LowCardinality(String),
    effective_rop      Nullable(DateTime64(0, 'UTC')),
    reject_reason      LowCardinality(String),
    first_wins         UInt64,
    ingest_time        DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(first_wins)
ORDER BY (run_id, rapp_id, rapp_version, action_id, record_type);

INSERT INTO default.rapp_actions_new SELECT * FROM default.rapp_actions;

EXCHANGE TABLES default.rapp_actions AND default.rapp_actions_new;

DROP TABLE default.rapp_actions_new;

ATTACH TABLE IF NOT EXISTS default.rapp_action_kafka;
