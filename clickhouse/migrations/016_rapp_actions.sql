-- rApp alerts, control requests and the simulator's control results (rapp.action.v1, key
-- target_dn; schemas/rapp-action.schema.json). record_type separates them:
--   alert           sleeping_cell.detected / .cleared (episode_id pairs them)
--   control         cell_sleep / cell_wake requested by an rApp (episode_id pairs them)
--   control_result  the simulator's answer to one request: same action_id, status applied
--                   (effective_rop set) or rejected (reject_reason set)
-- action_id is deterministic, so a repeated id is a duplicate. The simulator acts on the first
-- request with an id; this table keeps the first record per (run_id, action_id, record_type)
-- too: the version is first_wins = 2^63 - published_at in ms, so the earliest published record
-- has the highest version (a re-delivered or re-published record collapses onto it).
-- evidence is kept as the JSON object it was sent as.
-- rapp_actions_ingest is a Null table like ran_events_ingest: inserting fires the parser below,
-- so it can be tested without Kafka. 018_kafka_rapp_actions.sql feeds it from Kafka.
CREATE TABLE IF NOT EXISTS default.rapp_actions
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
ORDER BY (run_id, action_id, record_type);

CREATE TABLE IF NOT EXISTS default.rapp_actions_ingest
(
    raw             String,
    kafka_topic     String DEFAULT '',
    kafka_partition UInt64 DEFAULT 0,
    kafka_offset    UInt64 DEFAULT 0
)
ENGINE = Null;

-- Optional fields absent from a record type become '' (strings) or NULL (times); evidence '{}'.
CREATE MATERIALIZED VIEW IF NOT EXISTS default.rapp_actions_ingest_mv TO default.rapp_actions AS
WITH parseDateTime64BestEffort(JSONExtractString(raw, 'published_at'), 3, 'UTC') AS pub
SELECT
    JSONExtractString(raw, 'run_id')                                   AS run_id,
    JSONExtractString(raw, 'action_id')                                AS action_id,
    JSONExtractString(raw, 'record_type')                              AS record_type,
    JSONExtractString(raw, 'action_type')                              AS action_type,
    JSONExtractString(raw, 'rapp_id')                                  AS rapp_id,
    JSONExtractString(raw, 'rapp_version')                             AS rapp_version,
    JSONExtractString(raw, 'producer')                                 AS producer,
    JSONExtractString(raw, 'target_dn')                                AS target_dn,
    JSONExtractString(raw, 'cell_id')                                  AS cell_id,
    JSONExtractUInt(raw, 'gnb_id')                                     AS gnb_id,
    JSONExtractString(raw, 'episode_id')                               AS episode_id,
    parseDateTime64BestEffort(JSONExtractString(raw, 'data_time'), 0, 'UTC') AS data_time,
    pub                                                                AS published_at,
    parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'episode_start'), 0, 'UTC') AS episode_start,
    JSONExtractString(raw, 'confidence')                               AS confidence,
    if(JSONHas(raw, 'evidence'), JSONExtractRaw(raw, 'evidence'), '{}') AS evidence,
    JSONExtractString(raw, 'recommended_action')                       AS recommended_action,
    JSONExtractString(raw, 'reason')                                   AS reason,
    JSONExtractString(raw, 'status')                                   AS status,
    parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'effective_rop'), 0, 'UTC') AS effective_rop,
    JSONExtractString(raw, 'reject_reason')                            AS reject_reason,
    toUInt64(9223372036854775808) - toUInt64(toUnixTimestamp64Milli(pub)) AS first_wins
FROM default.rapp_actions_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'run_id') != ''
  AND match(JSONExtractString(raw, 'action_id'), '^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
  AND match(JSONExtractString(raw, 'episode_id'), '^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
  AND JSONExtractString(raw, 'target_dn') != ''
  AND (
       (JSONExtractString(raw, 'record_type') = 'alert'
        AND JSONExtractString(raw, 'action_type') IN ('sleeping_cell.detected', 'sleeping_cell.cleared'))
    OR (JSONExtractString(raw, 'record_type') = 'control'
        AND JSONExtractString(raw, 'action_type') IN ('cell_sleep', 'cell_wake'))
    OR (JSONExtractString(raw, 'record_type') = 'control_result'
        AND JSONExtractString(raw, 'action_type') IN ('cell_sleep', 'cell_wake')
        AND JSONExtractString(raw, 'status') IN ('applied', 'rejected'))
  )
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'data_time'), 0, 'UTC') IS NOT NULL
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.rapp_actions_ingest_bad_mv TO default.pm_kafka_errors AS
SELECT
    'parse'         AS stage,
    kafka_topic,
    kafka_partition,
    kafka_offset,
    'not a valid rapp action record (needs run_id, uuid5 action_id and episode_id, target_dn, a known record_type with a matching action_type (status applied|rejected on results), data_time, published_at)' AS error,
    raw
FROM default.rapp_actions_ingest
WHERE NOT (
        isValidJSON(raw)
    AND JSONExtractString(raw, 'run_id') != ''
    AND match(JSONExtractString(raw, 'action_id'), '^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
    AND match(JSONExtractString(raw, 'episode_id'), '^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
    AND JSONExtractString(raw, 'target_dn') != ''
    AND (
         (JSONExtractString(raw, 'record_type') = 'alert'
          AND JSONExtractString(raw, 'action_type') IN ('sleeping_cell.detected', 'sleeping_cell.cleared'))
      OR (JSONExtractString(raw, 'record_type') = 'control'
          AND JSONExtractString(raw, 'action_type') IN ('cell_sleep', 'cell_wake'))
      OR (JSONExtractString(raw, 'record_type') = 'control_result'
          AND JSONExtractString(raw, 'action_type') IN ('cell_sleep', 'cell_wake')
          AND JSONExtractString(raw, 'status') IN ('applied', 'rejected'))
    )
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'data_time'), 0, 'UTC') IS NOT NULL
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL
);
