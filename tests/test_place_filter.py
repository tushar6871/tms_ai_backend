"""Place filtering: resolution, the SQL predicate, and the cache key.

The bug these pin: no curated tool accepted a place, so a question about one
office was answered with the user's whole access ("9 sensors provisioned, 3
online") - numbers that were individually true and collectively the wrong answer.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests import conftest  # noqa: F401

import catalog
from tools.db_tools import _place_cache_key, _place_sensor_clause


class ResolvePlace(unittest.TestCase):
    """resolve_place delegates to resolve_entity; only the translation is new."""

    def _resolve(self, matches, reason=None):
        payload = {"term": "x", "matches": matches}
        if reason:
            payload["reason"] = reason
        with mock.patch.object(catalog, "resolve_entity", return_value=payload):
            return catalog.resolve_place("kumbha office", scope=object())

    def test_location_match_yields_location_ids(self):
        out = self._resolve([
            {"kind": "location", "id": 10, "name": "Kumbhamela office",
             "parent": "Kumbhamela ZP Building", "score": 0.95}
        ])
        self.assertTrue(out["matched"])
        self.assertEqual(out["location_ids"], {10})
        self.assertEqual(out["name"], "Kumbhamela office")

    def test_each_kind_maps_to_its_own_id_set(self):
        for kind, key in (("company", "company_ids"), ("location", "location_ids"),
                          ("area", "area_ids"), ("toilet", "toilet_ids"),
                          ("sensor", "sensor_ids")):
            out = self._resolve([{"kind": kind, "id": 1, "name": "n", "score": 1.0}])
            self.assertEqual(out[key], {1}, kind)

    def test_no_match_is_reported_not_silently_widened(self):
        # The critical behaviour: "matched: False" must never be read as
        # "no filter", or the answer silently becomes company-wide.
        out = self._resolve([], reason="not in scope")
        self.assertFalse(out["matched"])
        self.assertNotIn("location_ids", out)
        self.assertIn("reason", out)

    def test_unknown_kind_does_not_produce_a_filter(self):
        out = self._resolve([{"kind": "galaxy", "id": 1, "name": "n", "score": 1.0}])
        self.assertFalse(out["matched"])
        self.assertIn("reason", out)

    def test_near_ties_are_reported_as_alternatives(self):
        out = self._resolve([
            {"kind": "location", "id": 10, "name": "Kumbhamela office", "score": 0.95},
            {"kind": "location", "id": 11, "name": "Kumbhamela ZP Building", "score": 0.94},
        ])
        self.assertEqual(out["location_ids"], {10})
        self.assertEqual(len(out["alternatives"]), 1)

    def test_clear_winner_has_no_alternatives(self):
        out = self._resolve([
            {"kind": "location", "id": 10, "name": "Kumbhamela office", "score": 0.95},
            {"kind": "location", "id": 11, "name": "Somewhere else", "score": 0.60},
        ])
        self.assertNotIn("alternatives", out)


class PlaceSensorClause(unittest.TestCase):
    def test_unmatched_place_produces_no_predicate(self):
        self.assertEqual(_place_sensor_clause(None), ("", ()))
        self.assertEqual(_place_sensor_clause({"matched": False}), ("", ()))
        self.assertEqual(_place_sensor_clause({"matched": False, "location_ids": {10}}),
                         ("", ()))

    def test_location_predicate(self):
        sql, params = _place_sensor_clause({"matched": True, "location_ids": {10}})
        self.assertIn("ol.id IN (%s)", sql)
        self.assertEqual(params, (10,))

    def test_uses_org_aliases_the_join_already_provides(self):
        # ol / ar / t come from SENSOR_THRESHOLD_JOIN, so no extra join is needed.
        sql, _ = _place_sensor_clause(
            {"matched": True, "area_ids": {2}, "toilet_ids": {3}}
        )
        self.assertIn("ar.id", sql)
        self.assertIn("t.id", sql)

    def test_placeholders_match_param_count(self):
        sql, params = _place_sensor_clause({
            "matched": True, "company_ids": {1}, "location_ids": {2, 3},
            "area_ids": {4}, "toilet_ids": {5}, "sensor_ids": {6},
        })
        self.assertEqual(sql.count("%s"), len(params))
        self.assertEqual(params, (1, 2, 3, 4, 5, 6))

    def test_matched_with_no_ids_produces_nothing(self):
        self.assertEqual(_place_sensor_clause({"matched": True}), ("", ()))

    def test_empty_id_set_is_ignored(self):
        self.assertEqual(
            _place_sensor_clause({"matched": True, "location_ids": set()}), ("", ())
        )


class PlaceCacheKey(unittest.TestCase):
    """A stale cache would serve a filtered answer to an unfiltered question."""

    def test_unfiltered_is_none(self):
        self.assertIsNone(_place_cache_key(None))
        self.assertIsNone(_place_cache_key({"matched": False}))

    def test_different_places_differ(self):
        a = _place_cache_key({"matched": True, "location_ids": {10}})
        b = _place_cache_key({"matched": True, "location_ids": {11}})
        self.assertNotEqual(a, b)

    def test_filtered_differs_from_unfiltered(self):
        self.assertNotEqual(_place_cache_key({"matched": True, "location_ids": {10}}),
                            _place_cache_key(None))

    def test_same_place_is_stable_regardless_of_set_order(self):
        a = _place_cache_key({"matched": True, "location_ids": {10, 11}})
        b = _place_cache_key({"matched": True, "location_ids": {11, 10}})
        self.assertEqual(a, b)

    def test_key_is_hashable(self):
        hash(_place_cache_key({"matched": True, "location_ids": {10}, "area_ids": {2}}))

    def test_different_kinds_with_the_same_id_differ(self):
        # location 10 and area 10 are different places.
        self.assertNotEqual(_place_cache_key({"matched": True, "location_ids": {10}}),
                            _place_cache_key({"matched": True, "area_ids": {10}}))


if __name__ == "__main__":
    unittest.main()
