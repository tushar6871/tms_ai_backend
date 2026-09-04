"""Alarm tables are scoped by TOILET, not by tenant.

The bug this pins: `active_alarm`/`historical_alarm` were in ID_TABLES as
("company_id", "company_ids"). UserScope.company_ids is derived from the
company owning the user's SENSORS, so an area-granted user's company_ids covered
their whole tenant - and `SELECT * FROM active_alarm` through query_database
returned every toilet in it. Every other table in the system scopes precisely.
"""
from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

import schema
from scope import UserScope
from sql_guard import _toilet_grant_predicate, guard_sql


def _scope(grants, **over):
    fields = {
        "user_id": 7, "role": "sub_admin", "unrestricted": False,
        "company_ids": frozenset({4}), "location_ids": frozenset({10}),
        "area_ids": frozenset({20}), "toilet_ids": frozenset({30}),
        "sensor_ids": frozenset({40}), "windows": (), "source": "test",
        "grants": {k: frozenset(v) for k, v in grants.items()},
    }
    fields.update(over)
    return UserScope(**fields)


class Registration(unittest.TestCase):
    def test_alarm_tables_are_no_longer_company_scoped(self):
        self.assertNotIn("active_alarm", schema.ID_TABLES)
        self.assertNotIn("historical_alarm", schema.ID_TABLES)

    def test_alarm_tables_are_still_scoped_somewhere(self):
        # Falling out of every registry would make them unscoped, which is worse
        # than the leak this fix closes.
        self.assertIn("active_alarm", schema.scoped_tables())
        self.assertIn("historical_alarm", schema.scoped_tables())

    def test_they_scope_on_toilet_id(self):
        for tbl in ("active_alarm", "historical_alarm"):
            self.assertEqual(schema.INDIRECT_TABLES[tbl][0], "toilet_id", tbl)


class ToiletGrantPredicate(unittest.TestCase):
    def test_area_grant_does_not_mention_company(self):
        sql = _toilet_grant_predicate(_scope({"area": {20}}))
        self.assertIn("a2.id IN (20)", sql)
        self.assertNotIn("company", sql)

    def test_company_grant_uses_company(self):
        self.assertIn("ol2.company_id IN (4)",
                      _toilet_grant_predicate(_scope({"company": {4}})))

    def test_toilet_grant_uses_toilet(self):
        self.assertIn("t2.id IN (30)",
                      _toilet_grant_predicate(_scope({"toilet": {30}})))

    def test_mixed_grants_are_ored(self):
        sql = _toilet_grant_predicate(_scope({"location": {10}, "toilet": {30}}))
        self.assertIn(" OR ", sql)

    def test_no_grants_fails_closed(self):
        # The dangerous default. "1 = 0" not "" - an empty predicate would drop
        # the filter entirely.
        self.assertEqual(_toilet_grant_predicate(_scope({})), "1 = 0")


class GuardedSqlLeakTest(unittest.TestCase):
    """End-to-end through guard_sql, which is what query_database actually runs."""

    def _guarded(self, scope, sql="SELECT * FROM active_alarm"):
        return guard_sql(sql, scope)

    def test_area_granted_user_no_longer_gets_the_whole_tenant(self):
        out = self._guarded(_scope({"area": {20}}))
        self.assertIn("toilet_id IN", out)
        self.assertIn("a2.id IN (20)", out)
        # The old, leaky predicate must be gone.
        self.assertNotIn("company_id IN (4)", out)

    def test_the_predicate_is_a_toilet_subquery(self):
        out = self._guarded(_scope({"area": {20}}))
        self.assertIn("FROM toilets AS t2", out)
        self.assertIn("org_locations AS ol2", out)

    def test_company_granted_user_still_sees_their_tenant(self):
        # The fix must not over-restrict: a company grant legitimately covers
        # every toilet in that company, including ones with no sensor yet.
        out = self._guarded(_scope({"company": {4}}))
        self.assertIn("ol2.company_id IN (4)", out)

    def test_ungranted_user_gets_nothing(self):
        out = self._guarded(_scope({}))
        self.assertIn("1 = 0", out)

    def test_historical_alarm_is_scoped_too(self):
        out = self._guarded(_scope({"area": {20}}),
                            "SELECT * FROM historical_alarm")
        self.assertIn("toilet_id IN", out)
        self.assertIn("a2.id IN (20)", out)

    def test_join_across_both_alarm_tables_scopes_both(self):
        out = self._guarded(
            _scope({"area": {20}}),
            "SELECT * FROM active_alarm a JOIN historical_alarm h "
            "ON h.toilet_id = a.toilet_id",
        )
        self.assertEqual(out.count("FROM toilets AS t2"), 2)

    def test_result_is_still_valid_sql(self):
        import sqlglot
        sqlglot.parse_one(self._guarded(_scope({"area": {20}})), read="mysql")

    def test_toilet_grant_with_no_sensor_is_covered(self):
        # UserScope.toilet_ids is built only from sensor windows, so this toilet
        # is absent from it. Reading the raw grants is what makes it work.
        scope = _scope({"toilet": {99}}, toilet_ids=frozenset(), sensor_ids=frozenset())
        self.assertIn("t2.id IN (99)", self._guarded(scope))


if __name__ == "__main__":
    unittest.main()
