"""The SQL guard must make model-written SQL safe without a live database."""
from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from scope import DeviceWindow, UserScope
from sql_guard import SqlNotAllowed, guard_sql


def _scope() -> UserScope:
    return UserScope(
        user_id=7,
        role="company_admin",
        unrestricted=False,
        company_ids=frozenset({4}),
        location_ids=frozenset({4}),
        area_ids=frozenset({6, 7}),
        toilet_ids=frozenset({8}),
        sensor_ids=frozenset({11, 31}),
        windows=(
            DeviceWindow(
                device_id="AA:BB",
                sensor_id=11,
                installed_at=datetime(2026, 7, 3, 2, 14, 58),
                uninstalled_at=None,
            ),
            DeviceWindow(
                device_id="SHARED",
                sensor_id=31,
                installed_at=datetime(2026, 7, 5, 0, 17, 51),
                uninstalled_at=datetime(2026, 7, 21, 17, 56, 48),
            ),
        ),
        source="test",
    )


def _admin() -> UserScope:
    return UserScope(user_id=1, role="super_admin", unrestricted=True)


class TestScopeInjection(unittest.TestCase):
    def setUp(self) -> None:
        # table_columns() would otherwise hit INFORMATION_SCHEMA.
        self._patcher = patch(
            "tools.sql_tools.table_columns",
            return_value=["id", "active", "full_name", "password", "role",
                          "username", "company_id", "email"],
        )
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_fact_table_gets_device_and_time_bounds(self):
        out = guard_sql("SELECT AVG(nh3) FROM gases_data", _scope())
        self.assertIn("device_id = 'SHARED'", out)
        self.assertIn("created_at >= '2026-07-05 00:17:51'", out)
        self.assertIn("created_at < '2026-07-21 17:56:48'", out)

    def test_open_ended_install_has_no_upper_bound(self):
        out = guard_sql("SELECT AVG(nh3) FROM gases_data", _scope())
        head = out.split("device_id = 'SHARED'")[0]
        self.assertIn("device_id = 'AA:BB'", head)
        self.assertIn("created_at >= '2026-07-03 02:14:58'", head)

    def test_sensor_dimension_scoped_by_primary_key(self):
        out = guard_sql("SELECT name FROM sensor_master", _scope())
        self.assertIn("id IN (11, 31)", out)

    def test_union_branch_is_also_filtered(self):
        out = guard_sql(
            "SELECT device_id FROM gases_data UNION SELECT device_id FROM gases_data",
            _scope(),
        )
        self.assertEqual(out.count("device_id = 'SHARED'"), 2)

    def test_cte_is_filtered_and_not_treated_as_table(self):
        out = guard_sql(
            "WITH x AS (SELECT nh3 FROM gases_data) SELECT AVG(nh3) FROM x",
            _scope(),
        )
        self.assertIn("device_id = 'AA:BB'", out)
        # the CTE name itself must not be wrapped in a scope sub-select
        self.assertNotIn("FROM (SELECT * FROM x", out)

    def test_subquery_is_filtered(self):
        out = guard_sql(
            "SELECT * FROM sensor_master "
            "WHERE device_id IN (SELECT device_id FROM gases_data)",
            _scope(),
        )
        self.assertIn("id IN (11, 31)", out)
        self.assertIn("device_id = 'AA:BB'", out)

    def test_password_column_never_selectable(self):
        out = guard_sql("SELECT * FROM users", _scope())
        self.assertNotIn("password", out)
        self.assertIn("company_id IN (4)", out)

    def test_admin_still_loses_password_column(self):
        out = guard_sql("SELECT * FROM users", _admin())
        self.assertNotIn("password", out)

    def test_admin_is_not_scope_filtered(self):
        out = guard_sql("SELECT AVG(nh3) FROM gases_data", _admin())
        self.assertNotIn("device_id =", out)

    def test_empty_scope_denies_everything(self):
        empty = UserScope(user_id=99, role="user", unrestricted=False)
        out = guard_sql("SELECT AVG(nh3) FROM gases_data", empty)
        self.assertIn("1 = 0", out.replace("1=0", "1 = 0"))

    def test_row_cap_applied(self):
        out = guard_sql("SELECT device_id FROM gases_data", _scope())
        self.assertIn("LIMIT", out.upper())


class TestRejections(unittest.TestCase):
    def test_write_statements_rejected(self):
        for sql in (
            "DELETE FROM gases_data",
            "UPDATE gases_data SET nh3 = 0",
            "INSERT INTO gases_data (nh3) VALUES (1)",
            "DROP TABLE users",
        ):
            with self.assertRaises(SqlNotAllowed, msg=sql):
                guard_sql(sql, _scope())

    def test_stacked_statements_rejected(self):
        with self.assertRaises(SqlNotAllowed):
            guard_sql("SELECT 1; DROP TABLE users", _scope())

    def test_credential_table_blocked_for_admin_too(self):
        with self.assertRaises(SqlNotAllowed):
            guard_sql("SELECT * FROM password_otp", _admin())

    def test_unknown_table_rejected_for_scoped_user(self):
        with self.assertRaises(SqlNotAllowed):
            guard_sql("SELECT * FROM some_other_table", _scope())

    def test_unparseable_sql_rejected(self):
        with self.assertRaises(SqlNotAllowed):
            guard_sql("SELECT FROM WHERE ((", _scope())


if __name__ == "__main__":
    unittest.main()
