#!/usr/bin/env python3
"""Apply scale-performance DB migration (requires admin/write MySQL user)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pymysql
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

INDEXES = [
    "CREATE INDEX idx_gases_device_created ON gases_data (device_id, created_at DESC)",
    "CREATE INDEX idx_gases_device_rfid_created ON gases_data (device_id, rfid, created_at DESC)",
]

TABLE_SQL = (ROOT / "migrations" / "001_scale_performance.sql").read_text(encoding="utf-8")

BACKFILL = """
INSERT INTO device_latest_reading (
  device_id, created_at, nh3, h2s, co2, ch4, mos, water, person_count, rfid,
  last_clean_at, last_clean_rfid
)
SELECT g.device_id, g.created_at, g.nh3, g.h2s, g.co2, g.ch4, g.mos, g.water,
       g.person_count, g.rfid,
       IF(g.rfid IS NOT NULL, g.created_at, NULL),
       IF(g.rfid IS NOT NULL, g.rfid, NULL)
FROM gases_data g
INNER JOIN (
  SELECT device_id, MAX(created_at) AS max_time
  FROM gases_data
  GROUP BY device_id
) latest ON latest.device_id = g.device_id AND latest.max_time = g.created_at
ON DUPLICATE KEY UPDATE
  created_at      = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(created_at), device_latest_reading.created_at),
  nh3             = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(nh3), device_latest_reading.nh3),
  h2s             = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(h2s), device_latest_reading.h2s),
  co2             = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(co2), device_latest_reading.co2),
  ch4             = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(ch4), device_latest_reading.ch4),
  mos             = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(mos), device_latest_reading.mos),
  water           = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(water), device_latest_reading.water),
  person_count    = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(person_count), device_latest_reading.person_count),
  rfid            = IF(VALUES(created_at) >= device_latest_reading.created_at, VALUES(rfid), device_latest_reading.rfid),
  last_clean_at   = GREATEST(COALESCE(device_latest_reading.last_clean_at, '1970-01-01'), COALESCE(VALUES(last_clean_at), '1970-01-01')),
  last_clean_rfid = IF(COALESCE(VALUES(last_clean_at), '1970-01-01') >= COALESCE(device_latest_reading.last_clean_at, '1970-01-01'),
                       COALESCE(VALUES(last_clean_rfid), device_latest_reading.last_clean_rfid),
                       device_latest_reading.last_clean_rfid)
"""

TRIGGER = """
CREATE TRIGGER trg_gases_data_upsert_latest
AFTER INSERT ON gases_data
FOR EACH ROW
BEGIN
  INSERT INTO device_latest_reading (
    device_id, created_at, nh3, h2s, co2, ch4, mos, water, person_count, rfid,
    last_clean_at, last_clean_rfid
  ) VALUES (
    NEW.device_id, NEW.created_at, NEW.nh3, NEW.h2s, NEW.co2, NEW.ch4, NEW.mos,
    NEW.water, NEW.person_count, NEW.rfid,
    IF(NEW.rfid IS NOT NULL, NEW.created_at, NULL),
    IF(NEW.rfid IS NOT NULL, NEW.rfid, NULL)
  )
  ON DUPLICATE KEY UPDATE
    created_at      = IF(NEW.created_at >= device_latest_reading.created_at, NEW.created_at, device_latest_reading.created_at),
    nh3             = IF(NEW.created_at >= device_latest_reading.created_at, NEW.nh3, device_latest_reading.nh3),
    h2s             = IF(NEW.created_at >= device_latest_reading.created_at, NEW.h2s, device_latest_reading.h2s),
    co2             = IF(NEW.created_at >= device_latest_reading.created_at, NEW.co2, device_latest_reading.co2),
    ch4             = IF(NEW.created_at >= device_latest_reading.created_at, NEW.ch4, device_latest_reading.ch4),
    mos             = IF(NEW.created_at >= device_latest_reading.created_at, NEW.mos, device_latest_reading.mos),
    water           = IF(NEW.created_at >= device_latest_reading.created_at, NEW.water, device_latest_reading.water),
    person_count    = IF(NEW.created_at >= device_latest_reading.created_at, NEW.person_count, device_latest_reading.person_count),
    rfid            = IF(NEW.created_at >= device_latest_reading.created_at, NEW.rfid, device_latest_reading.rfid),
    last_clean_at   = IF(NEW.rfid IS NOT NULL AND (device_latest_reading.last_clean_at IS NULL OR NEW.created_at >= device_latest_reading.last_clean_at),
                         NEW.created_at, device_latest_reading.last_clean_at),
    last_clean_rfid = IF(NEW.rfid IS NOT NULL AND (device_latest_reading.last_clean_at IS NULL OR NEW.created_at >= device_latest_reading.last_clean_at),
                         NEW.rfid, device_latest_reading.last_clean_rfid);
END
"""


def _run(cur, sql: str, label: str) -> None:
    try:
        cur.execute(sql)
        print(f"  OK  {label}")
    except pymysql.err.OperationalError as exc:
        code = exc.args[0] if exc.args else 0
        if code in (1061, 1050, 1359):  # duplicate index / table / trigger exists
            print(f"  SKIP {label} ({exc.args[1] if len(exc.args) > 1 else exc})")
        else:
            raise


def main() -> int:
    admin_user = os.getenv("DB_ADMIN_USER", "").strip()
    admin_password = os.getenv("DB_ADMIN_PASSWORD", "").strip()
    if not admin_user:
        print("Set DB_ADMIN_USER and DB_ADMIN_PASSWORD (MySQL user with INDEX/TRIGGER privileges).")
        return 1

    host = os.getenv("DB_HOST", "127.0.0.1")
    port = int(os.getenv("DB_PORT", "3306"))
    db_name = os.getenv("DB_NAME", "senso_tms")
    print(f"Applying scale migration to {host}:{port}/{db_name} as {admin_user} ...")

    conn = pymysql.connect(
        host=host,
        port=port,
        user=admin_user,
        password=admin_password,
        database=db_name,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            for idx_sql in INDEXES:
                _run(cur, idx_sql, "index")
            _run(cur, TABLE_SQL, "device_latest_reading table")
            _run(cur, BACKFILL, "backfill latest readings")
            _run(cur, "DROP TRIGGER IF EXISTS trg_gases_data_upsert_latest", "drop old trigger")
            _run(cur, TRIGGER, "create trigger")
        print("Done. Restart the chatbot/API to pick up the fast path.")
        return 0
    except Exception as exc:
        print(f"Migration failed: {exc}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
