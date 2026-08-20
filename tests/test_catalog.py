"""Entity resolution is DB-driven: no hardcoded place names, no regex guessing."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from catalog import resolve_entity, scope_overview
from scope import DeviceWindow, UserScope

_ROWS = [
    {
        "sensor_id": 11, "device_id": "50:78:7D:1D:2B:D0", "sensor_name": "Toilet 2",
        "sensor_active": b"\x01", "zone": "River Ghat", "ward": "Alandi",
        "sensor_location": "Indriyani river ghat",
        "installed_at": None, "uninstalled_at": None,
        "toilet_id": 8, "toilet_name": "Z1 T2",
        "area_id": 6, "area_name": "River Ghat",
        "location_id": 4, "location_name": "Indriyani river ghat", "city": "Alandi",
        "company_id": 4, "company_name": "Alandi Devachi Mandir Samiti",
    },
    {
        "sensor_id": 31, "device_id": "50:78:7D:1D:ED:D4", "sensor_name": "Z2 T2",
        "sensor_active": b"\x00", "zone": "Zone 2", "ward": "Alandi",
        "sensor_location": "Indriyani river ghat",
        "installed_at": "2026-07-05 00:17:51", "uninstalled_at": "2026-07-21 17:56:48",
        "toilet_id": 14, "toilet_name": "Z2 T2",
        "area_id": 7, "area_name": "Zone 2",
        "location_id": 4, "location_name": "Indriyani river ghat", "city": "Alandi",
        "company_id": 4, "company_name": "Alandi Devachi Mandir Samiti",
    },
]


def _scope() -> UserScope:
    return UserScope(
        user_id=7, role="company_admin", unrestricted=False,
        company_ids=frozenset({4}), location_ids=frozenset({4}),
        area_ids=frozenset({6, 7}), sensor_ids=frozenset({11, 31}),
        windows=(DeviceWindow("50:78:7D:1D:2B:D0", 11), DeviceWindow("50:78:7D:1D:ED:D4", 31)),
        source="test",
    )


class TestResolveEntity(unittest.TestCase):
    def setUp(self):
        self._p = patch("catalog.run_query", return_value=_ROWS)
        self._p.start()
        self.addCleanup(self._p.stop)

    def test_exact_sensor_name(self):
        r = resolve_entity("Toilet 2", _scope())
        self.assertTrue(r["exact"])
        self.assertEqual(r["matches"][0]["name"], "Toilet 2")

    def test_case_insensitive(self):
        self.assertTrue(resolve_entity("tOiLeT 2", _scope())["exact"])

    def test_mac_address_resolves(self):
        r = resolve_entity("50:78:7D:1D:ED:D4", _scope())
        self.assertTrue(r["exact"])
        self.assertEqual(r["matches"][0]["device_id"], "50:78:7D:1D:ED:D4")

    def test_area_name_resolves(self):
        r = resolve_entity("zone 2", _scope(), kinds=["area"])
        self.assertEqual(r["matches"][0]["kind"], "area")

    def test_partial_location_name(self):
        r = resolve_entity("river ghat", _scope())
        self.assertGreater(r["match_count"], 0)

    def test_typo_still_matches(self):
        r = resolve_entity("Indriyani rivr ghat", _scope(), kinds=["location"])
        self.assertGreater(r["match_count"], 0)

    def test_out_of_scope_name_returns_no_matches(self):
        r = resolve_entity("Gera Office", _scope())
        self.assertEqual(r["match_count"], 0)

    def test_pronoun_is_not_a_place(self):
        """The old regex read 'this' as a location and rejected the whole query."""
        self.assertEqual(resolve_entity("this", _scope())["match_count"], 0)

    def test_historical_install_window_exposed(self):
        r = resolve_entity("Z2 T2", _scope(), kinds=["sensor"])
        self.assertEqual(r["matches"][0]["uninstalled_at"], "2026-07-21 17:56:48")

    def test_empty_term(self):
        self.assertEqual(resolve_entity("", _scope())["matches"], [])


_ORG_ROWS = [
    # a company that owns no sensor at all - invisible to a sensor-anchored sweep
    {"company_id": 1, "company_name": "Sensovibe", "location_id": None,
     "location_name": None, "area_id": None, "area_name": None,
     "toilet_id": None, "toilet_name": None},
    {"company_id": 4, "company_name": "Alandi Devachi Mandir Samiti",
     "location_id": 4, "location_name": "Indriyani river ghat",
     "area_id": 6, "area_name": "River Ghat", "toilet_id": 8, "toilet_name": "Z1 T2"},
]


class TestCatalogCompleteness(unittest.TestCase):
    """Regression: counting from a sensor-anchored catalog undercounted."""

    def test_sensorless_company_still_listed(self):
        def fake(sql, params=()):
            return _ORG_ROWS if "FROM companies" in " ".join(sql.split()) else _ROWS

        admin = UserScope(user_id=1, role="super_admin", unrestricted=True)
        with patch("catalog.run_query", side_effect=fake):
            o = scope_overview(admin)
        names = [c["name"] for c in o["companies"]]
        self.assertIn("Sensovibe", names)
        self.assertEqual(o["counts"]["company"], 2)

    def test_area_grant_does_not_widen_to_whole_company(self):
        from catalog import _org_filter

        area_scoped = UserScope(
            user_id=11, role="sub_admin", unrestricted=False,
            company_ids=frozenset({5}), grants={"area": frozenset({8})},
        )
        where, params = _org_filter(area_scoped)
        self.assertIn("a.id IN", where)
        self.assertNotIn("c.id IN", where)
        self.assertEqual(params, (8,))

    def test_company_grant_covers_whole_company(self):
        from catalog import _org_filter

        company_scoped = UserScope(
            user_id=7, role="company_admin", unrestricted=False,
            grants={"company": frozenset({4})},
        )
        where, params = _org_filter(company_scoped)
        self.assertIn("c.id IN", where)
        self.assertEqual(params, (4,))

    def test_no_grants_denies(self):
        from catalog import _org_filter

        where, _ = _org_filter(UserScope(user_id=99, role="user"))
        self.assertEqual(where, "1=0")


class TestScopeOverview(unittest.TestCase):
    def test_overview_lists_hierarchy(self):
        with patch("catalog.run_query", return_value=_ROWS):
            o = scope_overview(_scope())
        self.assertEqual([l["name"] for l in o["locations"]], ["Indriyani river ghat"])
        self.assertEqual(sorted(a["name"] for a in o["areas"]), ["River Ghat", "Zone 2"])
        self.assertEqual(o["counts"]["sensor"], 2)
        self.assertFalse(o["unrestricted"])

    def test_empty_scope_yields_nothing(self):
        empty = UserScope(user_id=99, role="user")
        with patch("catalog.run_query", return_value=[]):
            o = scope_overview(empty)
        self.assertEqual(o["locations"], [])


if __name__ == "__main__":
    unittest.main()
