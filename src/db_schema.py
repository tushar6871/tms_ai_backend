"""Detect optional scale features (device_latest_reading table, indexes)."""

from __future__ import annotations

import threading
from typing import Optional

from db import run_query
from logging_setup import get_logger

_LOG = get_logger("db_schema")

_lock = threading.Lock()
_has_latest_table: Optional[bool] = None


def has_device_latest_reading_table(refresh: bool = False) -> bool:
    """True when migrations/001_scale_performance.sql has been applied."""
    global _has_latest_table
    with _lock:
        if _has_latest_table is not None and not refresh:
            return _has_latest_table
    try:
        rows = run_query(
            """
            SELECT 1 AS ok
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_name = 'device_latest_reading'
            LIMIT 1
            """
        )
        found = bool(rows)
    except Exception as exc:
        _LOG.warning("device_latest_reading probe failed: %s", exc)
        found = False
    with _lock:
        _has_latest_table = found
    if found:
        _LOG.info("scale feature enabled: device_latest_reading table present")
    return found


def invalidate_feature_cache() -> None:
    global _has_latest_table
    with _lock:
        _has_latest_table = None
