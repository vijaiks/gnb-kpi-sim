-- minmax skip index on begin_time: a time-window query on pm_1m (and on the parameterized
-- rollup/KPI views, which filter pm_1m directly) skips granules outside the window. pm_1m is
-- sorted by (run_id, meas_obj_class, meas_obj_ldn, begin_time), so the primary key alone cannot
-- prune by time across LDNs. Valid with FINAL (use_skip_indexes_if_final, on by default).
ALTER TABLE default.pm_1m ADD INDEX IF NOT EXISTS idx_begin_time begin_time TYPE minmax GRANULARITY 1;

-- Build the index for parts written before it existed (a no-op on an empty table).
ALTER TABLE default.pm_1m MATERIALIZE INDEX idx_begin_time SETTINGS mutations_sync = 2;
