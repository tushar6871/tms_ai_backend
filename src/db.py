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


# Connection errors worth retrying: the server is momentarily out of slots or the
# socket died, and a slot may free up within a second or two.
#   1040 ER_CON_COUNT_ERROR      too many connections
#   1203 ER_TOO_MANY_USER_CONNECTIONS
#   2003 CR_CONN_HOST_ERROR      cannot connect
#   2006 CR_SERVER_GONE_ERROR
#   2013 CR_SERVER_LOST
# Deliberately NOT retried: 1045 access denied, 1044 no access to database,
# 1049 unknown database. Those are configuration, and retrying only delays a
# clear error message.
_RETRYABLE_ERRNOS = frozenset({1040, 1203, 2003, 2006, 2013})


def _is_retryable(exc: BaseException) -> bool:
    args = getattr(exc, "args", ())
    return bool(args) and args[0] in _RETRYABLE_ERRNOS


def _connect_once() -> pymysql.connections.Connection:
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


def _new_connection() -> pymysql.connections.Connection:
    """Open a connection, retrying briefly on transient server-side conditions.

    A shared MySQL server that is momentarily at its connection limit will often
    have a slot free a second later. Without this, one unlucky moment turns into
    a failed answer for the user. The budget is deliberately small so a server
    that is genuinely down still fails quickly rather than hanging the request.
    """
    attempts = max(1, get_settings().tms_db_connect_retries)
    delay = 0.25
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _connect_once()
        except Exception as exc:
            last = exc
            if attempt == attempts or not _is_retryable(exc):
                raise
            _LOG.warning(
                "mysql connect failed (attempt %d/%d), retrying in %.2fs: %s",
                attempt, attempts, delay, exc,
            )
            time.sleep(delay)
            delay *= 2
    raise last  # unreachable; keeps type checkers honest


def _pool_size() -> int:
    return max(1, get_settings().tms_db_pool_size)


def _ensure_pool() -> queue.Queue[pymysql.connections.Connection]:
    """Return the idle-connection queue. NEVER opens a connection.

    This used to eagerly fill the pool to `tms_db_pool_size` on every call, which
    caused two problems once the server was near its connection limit:

      * every single query re-attempted up to `pool_size` new connections, so a
        busy server got hammered by the very code that could not reach it;
      * `_new_connection()` raising propagated out of here - including out of
        `_return_connection`, where it stranded the connection being returned
        (see below). That leaked one connection per failed return, so pressure
        on the server made the leak worse: a feedback loop into "Too many
        connections".

    Connections are now opened lazily, one at a time, by `_borrow_connection`.
    """
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = queue.Queue(maxsize=_pool_size())
        return _POOL


def _borrow_connection() -> pymysql.connections.Connection:
    global _POOL_CREATED
    pool = _ensure_pool()
    try:
        conn = pool.get_nowait()
    except queue.Empty:
        conn = _new_connection()
        with _POOL_LOCK:
            _POOL_CREATED += 1
        return conn
    try:
        conn.ping(reconnect=True)
    except Exception as exc:
        _LOG.warning("mysql ping failed on borrow: %s", exc)
        try:
            conn.close()
        except Exception:
            pass
        with _POOL_LOCK:
            _POOL_CREATED = max(0, _POOL_CREATED - 1)
        conn = _new_connection()
        with _POOL_LOCK:
            _POOL_CREATED += 1
    return conn


def _return_connection(conn: pymysql.connections.Connection) -> None:
    """Give a connection back, or close it. Must never raise, never leak.

    It runs in the `finally` of `get_connection`, so raising here would both
    strand the connection AND replace the caller's real exception with this one.
    """
    global _POOL_CREATED

    def _discard() -> None:
        global _POOL_CREATED
        try:
            conn.close()
        except Exception:
            pass
        with _POOL_LOCK:
            _POOL_CREATED = max(0, _POOL_CREATED - 1)

    try:
        pool = _ensure_pool()
    except Exception as exc:  # defensive: the pool object alone cannot fail now
        _LOG.warning("could not reach the connection pool on return: %s", exc)
        _discard()
        return

    try:
        conn.ping(reconnect=True)
        pool.put_nowait(conn)
    except Exception:
        # Dead connection, or the idle pool is already full. Either way, close it
        # rather than letting it drift out of our accounting.
        _discard()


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


_TODAY_CACHE: tuple = (0.0, "")
_TODAY_TTL_SEC = 60.0


def db_today() -> str:
    """Today's date according to the DATABASE, not this process.

    Relative windows already use SQL NOW(), so they are immune - but a date
    defaulted from the app clock and then compared with DATE(created_at) is not.
    The container ships without TZ (so it runs UTC) while the data is written in
    IST, which silently made "today's report" mean yesterday for the first 5.5
    hours of every day. Asking the database removes the disagreement entirely.

    Cached briefly: this is called per tool invocation and the answer changes
    once a day. Falls back to the local date if the query fails, since a
    slightly wrong date beats no answer at all.
    """
    import time as _time

    global _TODAY_CACHE
    now = _time.monotonic()
    stamp, value = _TODAY_CACHE
    if value and now - stamp < _TODAY_TTL_SEC:
        return value
    try:
        rows = run_query("SELECT CURDATE() AS d")
        value = str(rows[0]["d"]) if rows else ""
    except Exception as exc:  # pragma: no cover - exercised only on DB outage
        _LOG.warning("db_today fell back to the local date: %s", exc)
        value = ""
    if not value:
        from datetime import date as _date

        value = str(_date.today())
    _TODAY_CACHE = (now, value)
    return value
