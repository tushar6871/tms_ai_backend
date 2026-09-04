"""Connection pool: no leaks, no raising on return, retry only what can recover.

The bug these pin: `_ensure_pool()` eagerly opened connections on EVERY call,
including from `_return_connection`. When the server was at its connection limit
that raised inside the `finally` of `get_connection`, so the connection being
returned was neither pooled nor closed - a leak that got worse the more loaded
the server was, and which also replaced the caller's real exception.
"""
from __future__ import annotations

import queue
import unittest
from unittest import mock

from tests import conftest  # noqa: F401

import db


class FakeConn:
    def __init__(self, alive=True):
        self.alive = alive
        self.closed = False

    def ping(self, reconnect=True):
        if not self.alive:
            raise RuntimeError("connection is dead")

    def close(self):
        self.closed = True


def _fresh_pool(maxsize=2):
    db._POOL = queue.Queue(maxsize=maxsize)
    db._POOL_CREATED = 0
    return db._POOL


class EnsurePoolOpensNothing(unittest.TestCase):
    def test_ensure_pool_never_opens_a_connection(self):
        db._POOL = None
        with mock.patch.object(db, "_new_connection",
                               side_effect=AssertionError("must not connect")):
            pool = db._ensure_pool()
        self.assertIsInstance(pool, queue.Queue)
        self.assertEqual(pool.qsize(), 0)

    def test_ensure_pool_is_idempotent(self):
        db._POOL = None
        self.assertIs(db._ensure_pool(), db._ensure_pool())


class ReturnConnection(unittest.TestCase):
    def test_healthy_connection_is_pooled(self):
        _fresh_pool()
        conn = FakeConn()
        db._return_connection(conn)
        self.assertEqual(db._POOL.qsize(), 1)
        self.assertFalse(conn.closed)

    def test_dead_connection_is_closed_not_pooled(self):
        _fresh_pool()
        conn = FakeConn(alive=False)
        db._return_connection(conn)
        self.assertEqual(db._POOL.qsize(), 0)
        self.assertTrue(conn.closed)

    def test_overflow_is_closed_not_leaked(self):
        _fresh_pool(maxsize=1)
        db._return_connection(FakeConn())
        extra = FakeConn()
        db._return_connection(extra)
        self.assertTrue(extra.closed)

    def test_pool_failure_closes_instead_of_leaking(self):
        # The original bug, reproduced: _ensure_pool blowing up during a return.
        _fresh_pool()
        conn = FakeConn()
        with mock.patch.object(db, "_ensure_pool",
                               side_effect=RuntimeError("too many connections")):
            db._return_connection(conn)
        self.assertTrue(conn.closed, "connection leaked on pool failure")

    def test_return_never_raises(self):
        # It runs in a `finally`; raising would mask the caller's real error.
        _fresh_pool()
        with mock.patch.object(db, "_ensure_pool", side_effect=RuntimeError("boom")):
            db._return_connection(FakeConn())          # must not raise
        boom = FakeConn()
        boom.close = mock.Mock(side_effect=RuntimeError("close failed"))
        boom.alive = False
        db._return_connection(boom)                     # must not raise


class ConnectRetry(unittest.TestCase):
    def _err(self, errno):
        import pymysql
        return pymysql.err.OperationalError(errno, "boom")

    def test_retries_too_many_connections_then_succeeds(self):
        good = FakeConn()
        calls = [self._err(1040), self._err(1040), good]
        with mock.patch.object(db, "_connect_once", side_effect=calls), \
             mock.patch.object(db.time, "sleep") as slept:
            self.assertIs(db._new_connection(), good)
        self.assertEqual(slept.call_count, 2)

    def test_gives_up_after_the_budget(self):
        with mock.patch.object(db, "_connect_once", side_effect=self._err(1040)), \
             mock.patch.object(db.time, "sleep"):
            with self.assertRaises(Exception) as ctx:
                db._new_connection()
        self.assertEqual(ctx.exception.args[0], 1040)

    def test_permanent_errors_are_not_retried(self):
        # Access denied / unknown database never recover; retrying only delays a
        # clear message.
        for errno in (1045, 1049, 1044):
            once = mock.Mock(side_effect=self._err(errno))
            with mock.patch.object(db, "_connect_once", once), \
                 mock.patch.object(db.time, "sleep") as slept:
                with self.assertRaises(Exception):
                    db._new_connection()
            self.assertEqual(once.call_count, 1, f"errno {errno} was retried")
            self.assertEqual(slept.call_count, 0)

    def test_retryable_classification(self):
        for errno in (1040, 1203, 2003, 2006, 2013):
            self.assertTrue(db._is_retryable(self._err(errno)), errno)
        for errno in (1045, 1049, 1146):
            self.assertFalse(db._is_retryable(self._err(errno)), errno)

    def test_non_mysql_exception_is_not_retryable(self):
        self.assertFalse(db._is_retryable(ValueError("nope")))


class BorrowAccounting(unittest.TestCase):
    def test_borrow_creates_lazily_when_pool_is_empty(self):
        _fresh_pool()
        made = FakeConn()
        with mock.patch.object(db, "_new_connection", return_value=made):
            self.assertIs(db._borrow_connection(), made)

    def test_borrow_replaces_a_dead_pooled_connection(self):
        _fresh_pool()
        dead = FakeConn(alive=False)
        db._POOL.put(dead)
        fresh = FakeConn()
        with mock.patch.object(db, "_new_connection", return_value=fresh):
            self.assertIs(db._borrow_connection(), fresh)
        self.assertTrue(dead.closed)


if __name__ == "__main__":
    unittest.main()
