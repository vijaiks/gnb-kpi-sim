-- NRCellRelation measurements (pm-record schema version 3): the `relations` array of an
-- NRCellCU record, one element per neighbour relation (ASSUMPTIONS.md C31). Stored on the
-- parent's pm_1m row as two parallel arrays: the relation DNs and, per relation, its
-- measurements (name -> value). Rows of other classes, and rows written before this
-- migration, have empty arrays. Relation-shaped views and the data API type come later
-- (P5.0 c). Safe to re-run: ADD COLUMN IF NOT EXISTS, and MODIFY QUERY replaces the ingest
-- query in place (no window in which pm_ingest has no view attached).

ALTER TABLE default.pm_1m
    ADD COLUMN IF NOT EXISTS rel_ldn Array(LowCardinality(String)),
    ADD COLUMN IF NOT EXISTS rel_counters Array(Map(LowCardinality(String), Float64));

ALTER TABLE default.pm_ingest_mv MODIFY QUERY
WITH
    JSONExtractKeysAndValuesRaw(raw, 'measurements') AS kv,
    arrayFilter(x -> JSONType(x.2) != 'Array', kv) AS nums,
    arrayFilter(x -> JSONType(x.2) = 'Array', kv) AS arrs,
    JSONExtractKeysAndValues(raw, 'vendor_ext', 'Float64') AS ve,
    JSONExtractArrayRaw(raw, 'relations') AS rels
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
    JSONExtract(raw, 'active_faults', 'Array(String)')                        AS active_faults,
    arrayMap(r -> JSONExtractString(r, 'meas_obj_ldn'), rels)                 AS rel_ldn,
    arrayMap(r -> mapFromArrays(
            arrayMap(p -> p.1, JSONExtractKeysAndValues(r, 'measurements', 'Float64')),
            arrayMap(p -> p.2, JSONExtractKeysAndValues(r, 'measurements', 'Float64'))),
        rels)                                                                 AS rel_counters
FROM default.pm_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'meas_obj_ldn') != ''
  AND JSONExtractString(raw, 'run_id') != ''
  AND JSONType(raw, 'measurements') = 'Object'
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'begin_time'), 0, 'UTC') IS NOT NULL;
