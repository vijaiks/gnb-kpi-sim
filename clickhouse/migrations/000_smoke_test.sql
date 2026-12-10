-- Phase 0 smoke table: lets Grafana prove it can query ClickHouse.
-- Idempotent on its own, and also tracked in schema_migrations by deploy/scripts/migrate.sh.
CREATE TABLE IF NOT EXISTS default.smoke_test
(
    id UInt32,
    ts DateTime,
    value Float64
)
ENGINE = ReplacingMergeTree
ORDER BY id;

-- ReplacingMergeTree on id: re-running the insert never adds logical duplicates.
INSERT INTO default.smoke_test
SELECT number AS id, now() - toIntervalMinute(number) AS ts, round(50 + 40 * sin(number / 5), 2) AS value
FROM numbers(60);
