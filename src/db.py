from __future__ import annotations

import queue
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional

import pymysql
from pymysql.cursors import DictCursor

from config import get_settings
from logging_setup import get_logger

_LOG = get_logger("db")

_POOL: queue.Queue[pymysql.connections.Connection] | None = None
_POOL_LOCK = threading.Lock()
_POOL_CREATED = 0


def _new_connection() -> pymysql.connections.Connection:
    settings = get_settings()
    return pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        cursorclass=DictCursor,
        autocommit=True,
        read_timeout=settings.tms_db_read_timeout,
        write_timeout=settings.tms_db_read_timeout,
        connect_timeout=settings.tms_db_connect_timeout,
    )


def _pool_size() -> int:
    return max(1, get_settings().tms_db_pool_size)


def _ensure_pool() -> queue.Queue[pymysql.connections.Connection]:
    global _POOL, _POOL_CREATED
    target = _pool_size()
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = queue.Queue(maxsize=target)
            _POOL_CREATED = 0
        while _POOL_CREATED < target:
            _POOL.put(_new_connection())
            _POOL_CREATED += 1
        return _POOL


def _borrow_connection() -> pymysql.connections.Connection:
    pool = _ensure_pool()
    try:
        conn = pool.get_nowait()
    except queue.Empty:
        conn = _new_connection()
    try:
        conn.ping(reconnect=True)
    except Exception as exc:
        _LOG.warning("mysql ping failed on borrow: %s", exc)
        try:
            conn.close()
        except Exception:
            pass
        conn = _new_connection()
    return conn


def _return_connection(conn: pymysql.connections.Connection) -> None:
    pool = _ensure_pool()
    try:
        conn.ping(reconnect=True)
        pool.put_nowait(conn)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        global _POOL_CREATED
        with _POOL_LOCK:
            _POOL_CREATED = max(0, _POOL_CREATED - 1)


@contextmanager
def get_connection():
    conn = _borrow_connection()
    try:
        yield conn
    finally:
        _return_connection(conn)


def close_shared_connection() -> None:
    global _POOL, _POOL_CREATED
    with _POOL_LOCK:
        if _POOL is None:
            return
        while True:
            try:
                conn = _POOL.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass
        _POOL = None
        _POOL_CREATED = 0


def _redact_sql(sql: str) -> str:
    return " ".join(sql.split())[:180]


def run_query(sql: str, params: Optional[Iterable[Any]] = None) -> List[Dict[str, Any]]:
    start = time.perf_counter()
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params or ())
                rows = list(cur.fetchall())
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        _LOG.info("sql ok rows=%d ms=%.1f | %s", len(rows), elapsed_ms, _redact_sql(sql))
        return rows
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        _LOG.error("sql fail ms=%.1f err=%s | %s", elapsed_ms, exc, _redact_sql(sql))
        raise
