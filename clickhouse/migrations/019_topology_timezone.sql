-- topology.timezone: the IANA time zone of the site, from ran.topology.v1 (topology schema
-- version 3). rApps use it for hour-of-day / hour-of-week baselines in local time (a DST change
-- moves the traffic by one UTC hour). Records published before version 3 have no timezone:
-- the column is '' for them (republish the run's topology to fill it).
-- The ingest view is changed in place (MODIFY QUERY), so no record is lost meanwhile.
ALTER TABLE default.topology
    ADD COLUMN IF NOT EXISTS timezone LowCardinality(String) DEFAULT '' AFTER carrier;

ALTER TABLE default.topology_ingest_mv MODIFY QUERY
SELECT
    JSONExtractString(raw, 'run_id')                                 AS run_id,
    JSONExtractString(raw, 'dn')                                     AS dn,
    JSONExtractString(raw, 'meas_obj_class')                         AS meas_obj_class,
    JSONExtractUInt(raw, 'gnb_id')                                   AS gnb_id,
    JSONExtractString(raw, 'cell_id')                                AS cell_id,
    JSONExtractString(raw, 'cell_group')                             AS cell_group,
    JSONExtractString(raw, 'persona')                                AS persona,
    JSONExtractString(raw, 'carrier')                                AS carrier,
    JSONExtractString(raw, 'timezone')                               AS timezone,
    JSONExtract(raw, 'neighbour_cell_ids', 'Array(String)')          AS neighbour_cell_ids,
    JSONExtract(raw, 'neighbour_dns', 'Array(String)')               AS neighbour_dns,
    JSONExtractString(raw, 'config_hash')                            AS config_hash,
    JSONExtractString(raw, 'scenario_id')                            AS scenario_id,
    parseDateTime64BestEffort(JSONExtractString(raw, 'published_at'), 3, 'UTC') AS published_at
FROM default.topology_ingest
WHERE isValidJSON(raw)
  AND JSONExtractString(raw, 'run_id') != ''
  AND JSONExtractString(raw, 'dn') != ''
  AND JSONExtractString(raw, 'meas_obj_class') IN ('NRCellDU', 'NRCellCU', 'GNBCUUPFunction', 'PEE')
  AND parseDateTime64BestEffortOrNull(JSONExtractString(raw, 'published_at'), 3, 'UTC') IS NOT NULL;
