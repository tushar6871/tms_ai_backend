-- 002_scope_indexes.sql
--
-- Indexes for the (device_id, timestamp) tenant predicate.
--
-- Ownership of a fact row is decided by which sensor installation was live at
-- its timestamp, because sensor_master.device_id is reused across sites and
-- gases_data.toilet_id is NULL for every row. Every scoped query therefore
-- filters on (device_id, <time column>).
--
-- gases_data and sensor_master are already covered:
--     gases_data.idx_device_time        (device_id, created_at)
--     sensor_master.idx_sensor_device_active (device_id, uninstalled_at)
--
-- cleaner_log and toilet_feedback are NOT, so those scope filters currently do
-- a full scan. Both tables are small today (52 and 6 rows), so this is
-- pre-emptive rather than urgent - apply it before either grows.
--
-- MUST be run by an account with DDL rights. The chatbot's account is
-- GRANT SELECT only and cannot apply this.
--
-- Verify afterwards with:
--     SELECT TABLE_NAME, INDEX_NAME, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX)
--     FROM INFORMATION_SCHEMA.STATISTICS
--     WHERE TABLE_SCHEMA = DATABASE()
--       AND TABLE_NAME IN ('cleaner_log','toilet_feedback')
--     GROUP BY TABLE_NAME, INDEX_NAME;

-- MySQL has no CREATE INDEX IF NOT EXISTS; re-running a statement that already
-- applied fails with error 1061, which is safe to ignore.

ALTER TABLE cleaner_log
    ADD INDEX idx_cl_device_in (device_id, in_time);

ALTER TABLE toilet_feedback
    ADD INDEX idx_tf_device_created (device_id, created_at);

-- Supports the "unresolved feedback" path, which filters status then orders by date.
ALTER TABLE toilet_feedback
    ADD INDEX idx_tf_status_created (status, created_at);
