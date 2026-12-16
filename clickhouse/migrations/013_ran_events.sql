-- Fault labels and scenario events (ran.event.v1, key fault_id; schemas/event-record.schema.json).
-- One start and one end record per fault / event occurrence. ReplacingMergeTree on
-- (run_id, fault_id, phase) with version published_at: a re-delivered label collapses to one row.
-- ran_events_ingest is a Null table like pm_ingest: inserting fires the parser below, so it can
-- be tested without Kafka (tests/integration). 014_kafka_ran_events.sql feeds it from Kafka.
CREATE TABLE IF NOT EXISTS default.ran_events
(
    run_id            LowCardinality(String),
    fault_id          String,
    phase             LowCardinality(String),
    type              LowCardinality(String),
    source            LowCardinality(String),
    scenario_event_id String,
    scenario_kind     LowCardinality(String),
    parent_fault_id   String,
    gnb_id            UInt32,
    target_dns        Array(String),
    start_time        DateTime64(0, 'UTC'),
    end_time          DateTime64(0, 'UTC'),
    params            Map(LowCardinality(String), Float64),
    published_at      DateTime64(3, 'UTC'),
    truncated         UInt8,
    ingest_time       DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(published_at)
ORDER BY (run_id, fault_id, phase);

CREATE TABLE IF NOT EXISTS default.ran_events_ingest
(
    raw             String,
    kafka_topic     String DEFAULT '',
    kafka_partition UInt64 DEFAULT 0,
    kafka_offset    UInt64 DEFAULT 0
)
ENGINE = Null;

-- scenario is null for faults: its fields are then ''.
CREATE MATERIALIZED VIEW IF NOT EXISTS default.ran_events_ingest_mv TO default.ran_events AS
SELECT
    JSONExtractString(raw, 'run_id')                                   AS run_id,
    JSONExtractString(raw, 'fault_id')                                 AS fault_id,
    JSONExtractString(raw, 'phase')                                    AS phase,
    JSONExtractString(raw, 'type')                                     AS type,
    JSONExtractString(raw, 'source')                                   AS source,
    JSONExtractString(raw, 'scenario', 'event_id')                     AS scenario_event_id,
    JSONExtractString(raw, 'scenario', 'kind')                         AS scenario_kind,
    JSONExtractString(raw, 'scenario', 'parent_fault_id')              AS parent_fault_id,
    JSONExtractUInt(raw, 'gnb_id')                                     AS gnb_id,
    JSONExtract(raw, 'target_dns', 'Array(String)')                    AS target_dns,
    parseDateTime64BestEffort(JSONExtractString(raw, 'start'), 0, 'UTC') AS start_time,
    parseDateTime64BestEffort(JSONExtractString(raw, 'end'), 0, 'UTC')  AS end_time,
    JSONExtract(raw, 'params', 'Map(String, Float64)')                 AS params,
    parseDateTime64BestEffort(JSONExtractString(raw, 'published_at'), 3, 'UTC') AS published_at,
    toUInt8(JSONExtractBool(raw, 'truncated'))                         AS truncated
FROM default.ran_events_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'run_id') != ''
  AND JSONExtractString(raw, 'fault_id') != ''
  AND JSONExtractString(raw, 'phase') IN ('start', 'end')
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'start'), 0, 'UTC') IS NOT NULL
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'end'), 0, 'UTC') IS NOT NULL
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL;

CREATE MATERIALIZED VIEW IF NOT EXISTS default.ran_events_ingest_bad_mv TO default.pm_kafka_errors AS
SELECT
    'parse'         AS stage,
    kafka_topic,
    kafka_partition,
    kafka_offset,
    'not a valid event record (needs run_id, fault_id, phase start|end, start, end, published_at)' AS error,
    raw
FROM default.ran_events_ingest
WHERE NOT (
        isValidJSON(raw)
    AND JSONExtractString(raw, 'run_id') != ''
    AND JSONExtractString(raw, 'fault_id') != ''
    AND JSONExtractString(raw, 'phase') IN ('start', 'end')
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'start'), 0, 'UTC') IS NOT NULL
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'end'), 0, 'UTC') IS NOT NULL
    AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL
);

-- One row per fault / scenario event occurrence of a run that overlaps [from, to):
--   start_time   planned start (= begin_time of the first affected ROP)
--   planned_end  planned end (exclusive), from the start label; NULL without a start label
--   end_time     end from the end label: planned end, or the real stop time when truncated;
--                NULL while the occurrence is still open (no end label yet)
--   start_labels / end_labels  number of labels per phase (1 and 1 when complete)
--   label_status 'ok': start and end label, and the end is the planned end, or (truncated)
--                a stop time inside (start_time, planned_end); 'open': no end label yet;
--                'no_start': end label without a start label; 'bad_end': any other end
-- Faults (type != 'scenario_event') are exactly what the engine applied: the records listed in
-- target_dns carry fault_id in active_faults for every ROP in [start_time, end_time).
--   SELECT * FROM default.fault_periods(run_id = 'r', from = '2026-01-05 00:00:00',
--       to = '2026-01-06 00:00:00')
-- The subquery renames the inputs so an aggregate never reads an output alias of the same name.
CREATE OR REPLACE VIEW default.fault_periods AS
SELECT
    run_id,
    fault_id,
    any(e_type)                                                   AS type,
    any(e_source)                                                 AS source,
    any(e_gnb_id)                                                 AS gnb_id,
    any(e_dns)                                                    AS target_dns,
    any(e_kind)                                                   AS scenario_kind,
    any(e_parent)                                                 AS parent_fault_id,
    any(e_params)                                                 AS params,
    min(e_start)                                                  AS start_time,
    if(countIf(phase = 'start') > 0, anyIf(e_end, phase = 'start'), NULL) AS planned_end,
    if(countIf(phase = 'end') > 0, anyIf(e_end, phase = 'end'), NULL)     AS end_time,
    toUInt8(maxIf(e_truncated, phase = 'end'))                    AS truncated,
    countIf(phase = 'start')                                      AS start_labels,
    countIf(phase = 'end')                                        AS end_labels,
    multiIf(start_labels = 0, 'no_start',
            end_labels = 0, 'open',
            truncated = 0 AND end_time != planned_end, 'bad_end',
            truncated = 1 AND NOT (end_time > start_time AND end_time < planned_end), 'bad_end',
            'ok')                                                 AS label_status
FROM (
    SELECT run_id, fault_id, phase, type AS e_type, source AS e_source, gnb_id AS e_gnb_id,
           target_dns AS e_dns, scenario_kind AS e_kind, parent_fault_id AS e_parent,
           params AS e_params, start_time AS e_start, end_time AS e_end, truncated AS e_truncated
    FROM default.ran_events FINAL
    WHERE run_id = {run_id:String})
GROUP BY run_id, fault_id
HAVING start_time < {to:DateTime64(0, 'UTC')}
   AND coalesce(end_time, planned_end, start_time) > {from:DateTime64(0, 'UTC')};

-- Label check of a run (verify-run.sh): every (record, ROP, fault) where pm_1m active_faults and
-- the fault labels disagree. Empty when they match exactly.
--   problem 'missing_in_pm':  a label says the fault covers this record and ROP, active_faults
--                             does not list it
--   problem 'not_in_labels':  active_faults lists the fault outside its labels' target_dns or
--                             [start_time, end_time)
-- The labelled window is [start, end) of the end label (planned end, or the stop time when
-- truncated); a fault without an end label is covered up to its planned end. ROP times step by
-- the run's granularity_sec. pm_1m duplicates collapse in the DISTINCT (no FINAL needed).
--   SELECT problem, count() FROM default.fault_label_mismatch(run_id = 'r') GROUP BY problem
CREATE OR REPLACE VIEW default.fault_label_mismatch AS
SELECT
    ldn AS meas_obj_ldn,
    t   AS begin_time,
    fid AS fault_id,
    if(seen = 1, 'missing_in_pm', 'not_in_labels') AS problem
FROM (
    SELECT ldn, t, fid, groupBitOr(src) AS seen
    FROM (
        SELECT dn AS ldn, f_start + toIntervalSecond(off) AS t, fault_id AS fid, toUInt8(1) AS src
        FROM (
            SELECT
                fault_id,
                any(target_dns) AS f_dns,
                min(start_time) AS f_start,
                if(countIf(phase = 'end') > 0, anyIf(end_time, phase = 'end'),
                   anyIf(end_time, phase = 'start')) AS f_end
            FROM default.ran_events FINAL
            WHERE run_id = {run_id:String} AND type != 'scenario_event'
            GROUP BY fault_id)
        ARRAY JOIN f_dns AS dn
        ARRAY JOIN range(0, toUInt32(greatest(dateDiff('second', f_start, f_end), 0)),
                         toUInt32(greatest(
                             (SELECT any(granularity_sec) FROM default.pm_1m
                              WHERE run_id = {run_id:String}), 1))) AS off
        UNION ALL
        SELECT DISTINCT meas_obj_ldn AS ldn, begin_time AS t, fid, toUInt8(2) AS src
        FROM default.pm_1m
        ARRAY JOIN active_faults AS fid
        WHERE run_id = {run_id:String} AND notEmpty(active_faults))
    GROUP BY ldn, t, fid)
WHERE seen != 3;
