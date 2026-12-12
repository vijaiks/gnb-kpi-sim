-- One row per completed simulator run: which config produced the data in pm_1m for a run_id.
-- config_hash = sha256 of the scenario JSON in canonical form (keys sorted, no whitespace);
-- see sim/config/loader.py::config_hash. A re-run of a run_id deletes its row first and writes
-- a new one only after every pm_1m row is in, so a row here means the run is complete.
CREATE TABLE IF NOT EXISTS default.sim_runs
(
    run_id         String,
    seed           UInt64,
    config_hash    String,
    schema_version LowCardinality(String),
    scenario_id    LowCardinality(String),
    start_utc      DateTime64(0, 'UTC'),
    days           UInt32,
    rows           UInt64,
    finished_at    DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(finished_at)
ORDER BY run_id;
