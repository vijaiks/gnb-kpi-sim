# Backlog

Ideas and follow-ups that are not part of the current phase. Each item names the phase where it
is expected to be picked up.

## Phase 6

- **Consider a time-sorted projection on `pm_1m` for cross-cell time-range queries at larger
  scale.** `pm_1m` is sorted cell-first (`run_id, meas_obj_class, meas_obj_ldn, begin_time`),
  which suits per-cell time series. A query over all cells for a time window instead relies on
  the minmax index on `begin_time` and the 512-row granules. It reads about one boundary
  granule per cell plus the window's own granules: about 0.71M rows for 1 day and 150 cells,
  for 432,000 rows in the window. That cost grows with the number of cells. A projection
  sorted by `(run_id, begin_time, ...)` would make such reads proportional to the window.
  Check before adopting:
  - how projections behave with ReplacingMergeTree and FINAL
    (`deduplicate_merge_projection_mode`);
  - the extra storage;
  - the effect on merge cost.
