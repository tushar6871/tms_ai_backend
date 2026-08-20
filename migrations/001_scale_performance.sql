-- TMS scale performance migration (run with scripts/apply_scale_migration.py)

-- 1) Index for time-range and latest-per-device lookups
--    (ignore error 1061 duplicate key name if re-run)

-- 2) Denormalized latest reading per device

CREATE TABLE IF NOT EXISTS device_latest_reading (
  device_id       VARCHAR(64)  NOT NULL PRIMARY KEY,
  created_at      DATETIME(3)  NOT NULL,
  nh3             DOUBLE       NULL,
  h2s             DOUBLE       NULL,
  co2             DOUBLE       NULL,
  ch4             DOUBLE       NULL,
  mos             DOUBLE       NULL,
  water           DOUBLE       NULL,
  person_count    INT          NULL,
  rfid            VARCHAR(64)  NULL,
  last_clean_at   DATETIME(3)  NULL,
  last_clean_rfid VARCHAR(64)  NULL,
  updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
                               ON UPDATE CURRENT_TIMESTAMP,
  INDEX idx_dlr_created_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
