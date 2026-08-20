"""Scope resolution: tiered, DB-derived, and fail-closed."""
from __future__ import annotations

import unittest
from unittest.mock import patch

import scope as scope_mod
from scope import resolve_scope


class _FakeDB:
    """Answers the handful of queries resolve_scope issues, by fragment match."""

    def __init__(self, user_row=None, grants=None, windows=None):
        self.user_row = user_row
        self.grants = grants or {}
        self.windows = windows or []
        self.expanded_sql = None

    def __call__(self, sql, params=()):
        s = " ".join(sql.split())
        if "FROM users" in s:
            return [self.user_row] if self.user_row else []
        if "user_scope_assignment" in s:
            return self.grants.get("scope", [])
        if "user_company_assignment" in s:
            return self.grants.get("company", [])
        if "user_location_assignment" in s:
            return self.grants.get("location", [])
        if "user_sensor_assignment" in s:
            return self.grants.get("sensor", [])
        if "FROM sensor_master" in s:
            self.expanded_sql = s
            return self.windows
        return []


def _window(sensor_id, device_id="AA:BB", company_id=4):
    return {
        "sensor_id": sensor_id,
        "device_id": device_id,
        "name": f"S{sensor_id}",
        "active": b"\x01",
        "installed_at": None,
        "uninstalled_at": None,
        "toilet_id": 1,
        "area_id": 6,
        "location_id": 4,
        "company_id": company_id,
    }


class TestScopeTiers(unittest.TestCase):
    def setUp(self):
        scope_mod.clear_scope_cache()
        self.addCleanup(scope_mod.clear_scope_cache)

    def test_super_admin_is_unrestricted(self):
        db = _FakeDB(user_row={"id": 1, "role": "SUPER_ADMIN", "company_id": 1})
        with patch("scope.run_query", db):
            s = resolve_scope(1, "SUPER_ADMIN")
        self.assertTrue(s.unrestricted)

    def test_role_comes_from_db_not_caller(self):
        """A caller claiming admin must not gain admin rights."""
        db = _FakeDB(
            user_row={"id": 7, "role": "COMPANY_ADMIN", "company_id": 4},
            windows=[_window(11)],
        )
        with patch("scope.run_query", db):
            s = resolve_scope(7, "super_admin")
        self.assertFalse(s.unrestricted)
        self.assertEqual(s.role, "company_admin")

    def test_company_admin_without_grants_falls_back_to_own_company(self):
        db = _FakeDB(
            user_row={"id": 7, "role": "COMPANY_ADMIN", "company_id": 4},
            windows=[_window(11), _window(31)],
        )
        with patch("scope.run_query", db):
            s = resolve_scope(7, "COMPANY_ADMIN")
        self.assertEqual(s.source, "home_company_fallback")
        self.assertEqual(s.sensor_ids, frozenset({11, 31}))
        self.assertIn("ol.company_id IN", db.expanded_sql)

    def test_plain_user_without_grants_is_denied(self):
        """The old code returned [] here, which callers read as 'no filter'."""
        db = _FakeDB(user_row={"id": 4, "role": "USER", "company_id": 2})
        with patch("scope.run_query", db):
            s = resolve_scope(4, "USER")
        self.assertFalse(s.unrestricted)
        self.assertTrue(s.is_empty)
        self.assertEqual(s.source, "no_grants")

    def test_explicit_grants_win_over_company_fallback(self):
        db = _FakeDB(
            user_row={"id": 11, "role": "SUB_ADMIN", "company_id": 5},
            grants={"scope": [{"scope_type": "AREA", "scope_ref_id": 8, "company_id": 5}]},
            windows=[_window(36, company_id=5)],
        )
        with patch("scope.run_query", db):
            s = resolve_scope(11, "SUB_ADMIN")
        self.assertEqual(s.source, "explicit_grants")
        self.assertIn("a.id IN", db.expanded_sql)

    def test_legacy_sensor_assignment_still_honoured(self):
        db = _FakeDB(
            user_row={"id": 4, "role": "USER", "company_id": 2},
            grants={"sensor": [{"sensor_id": 3, "toilet_id": 1}]},
            windows=[_window(3, company_id=2)],
        )
        with patch("scope.run_query", db):
            s = resolve_scope(4, "USER")
        self.assertEqual(s.sensor_ids, frozenset({3}))
        self.assertIn("sm.id IN", db.expanded_sql)

    def test_unknown_user_denied(self):
        db = _FakeDB(user_row=None)
        with patch("scope.run_query", db):
            s = resolve_scope(999, "USER")
        self.assertTrue(s.is_empty)
        self.assertEqual(s.source, "unknown_user")

    def test_inactive_or_missing_user_never_unrestricted(self):
        db = _FakeDB(user_row=None)
        with patch("scope.run_query", db):
            s = resolve_scope(999, "admin_typo")
        self.assertFalse(s.unrestricted)


if __name__ == "__main__":
    unittest.main()
