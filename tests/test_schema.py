"""schema.py is the single source of truth; these tests keep it honest.

The drift tests hit the live database on purpose: if someone adds a table or
renames a column, CI fails here instead of the chatbot quietly producing a wrong
answer months later (which is exactly how the 'how many companies' bug happened).
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import schema


class TestRegistryShape(unittest.TestCase):
    def test_no_table_has_two_conflicting_rules(self):
        buckets = (
            set(schema.DEVICE_TIME_TABLES),
            set(schema.ID_TABLES),
            set(schema.INDIRECT_TABLES),
        )
        for i, a in enumerate(buckets):
            for b in buckets[i + 1:]:
                self.assertEqual(a & b, set(), "table appears in two scope registries")

    def test_blocked_tables_are_not_also_scoped(self):
        self.assertEqual(schema.BLOCKED_TABLES & schema.scoped_tables(), frozenset())

    def test_indirect_templates_only_use_known_placeholders(self):
        allowed = {"device_time", "company_ids", "sensor_ids", "toilet_grants"}
        for tbl, (_col, tpl) in schema.INDIRECT_TABLES.items():
            rendered = tpl.format(device_time="1=1", company_ids="1", sensor_ids="1",
                                  toilet_grants="1=1")
            self.assertNotIn("{", rendered, f"{tbl}: unknown placeholder in template")

    def test_blocked_tables_are_hidden_from_the_model(self):
        with patch("schema.get_settings") as gs:
            gs.return_value.tms_schema_exclude_tables = ()
            self.assertTrue(schema.BLOCKED_TABLES <= schema.hidden_from_model())

    def test_extra_exclusions_are_honoured(self):
        with patch("schema.get_settings") as gs:
            gs.return_value.tms_schema_exclude_tables = ("some_noisy_table",)
            self.assertIn("some_noisy_table", schema.hidden_from_model())


class TestCompactSchema(unittest.TestCase):
    """Regression for the stale hardcoded _TMS_TABLES list."""

    _FAKE = (
        "companies(id bigint, name varchar)\n"
        "org_locations(id bigint, name varchar, company_id bigint)\n"
        "areas(id bigint, name varchar, location_id bigint)\n"
        "gases_data(id bigint, device_id varchar, created_at datetime)\n"
        "password_otp(id bigint, otp_code varchar)"
    )

    def setUp(self):
        schema.reset_cache()
        self.addCleanup(schema.reset_cache)

    def _compact(self, exclude=()):
        with patch("schema.describe_schema", return_value=self._FAKE), \
             patch("schema.get_settings") as gs:
            gs.return_value.tms_schema_exclude_tables = exclude
            return schema.describe_schema_compact(refresh=True)

    def test_org_tables_are_visible_to_the_model(self):
        out = self._compact()
        for t in ("companies", "org_locations", "areas"):
            self.assertIn(t, out, f"{t} must be visible or the model miscounts")

    def test_blocked_table_never_advertised(self):
        self.assertNotIn("password_otp", self._compact())

    def test_configured_exclusion_removed(self):
        self.assertNotIn("areas(", self._compact(exclude=("areas",)))

    def test_derived_from_live_db_not_a_literal_list(self):
        self.assertFalse(hasattr(schema, "_TMS_TABLES"))
        import tools.sql_tools as st
        self.assertFalse(hasattr(st, "_TMS_TABLES"))


class TestLiveDrift(unittest.TestCase):
    """Compares schema.py against the real database."""

    def test_schema_description_matches_live_database(self):
        try:
            problems = schema.validate()
        except Exception as exc:  # no DB in this environment
            self.skipTest(f"database unavailable: {exc}")
        self.assertEqual(problems, [], "schema drift:\n  - " + "\n  - ".join(problems))

    def test_every_live_table_is_reachable_or_deliberately_blocked(self):
        try:
            live = schema.live_tables(refresh=True)
        except Exception as exc:
            self.skipTest(f"database unavailable: {exc}")
        unhandled = live - schema.scoped_tables() - schema.BLOCKED_TABLES - schema.OPTIONAL_TABLES
        self.assertEqual(unhandled, set(),
                         f"tables with no scope rule: {sorted(unhandled)}")


class TestSqlGuardUsesSchemaModule(unittest.TestCase):
    def test_guard_registries_are_the_schema_ones(self):
        import sql_guard
        self.assertIs(sql_guard.BLOCKED_TABLES, schema.BLOCKED_TABLES)
        self.assertIs(sql_guard._ID_TABLES, schema.ID_TABLES)
        self.assertIs(sql_guard._DEVICE_TIME_TABLES, schema.DEVICE_TIME_TABLES)
        self.assertIs(sql_guard._INDIRECT_TABLES, schema.INDIRECT_TABLES)


if __name__ == "__main__":
    unittest.main()
