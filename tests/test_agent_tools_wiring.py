"""The new tools are actually registered, and a bad place does not widen scope.

The bug these pin: there was no alerts tool at all, so "which devices are in
warning state" was answered inconsistently depending on whether the model chose
to write SQL; and no tool took a place, so a question about one office was
answered with the user's whole access.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from tests import conftest  # noqa: F401

import tools.agent_tools as at


class _Scope:
    unrestricted = False
    user_id = 7
    role = "company_admin"
    company_ids = frozenset({4})
    location_ids = frozenset({10})
    area_ids = frozenset({20})
    toilet_ids = frozenset({30})
    sensor_ids = frozenset({40, 41, 42})
    windows = ()
    source = "test"
    grants = {"location": {10}}


def _build(**patches):
    """build_tools with every DB-touching dependency stubbed."""
    defaults = {
        "resolve_scope": mock.DEFAULT,
        "shared_device_ids": mock.DEFAULT,
    }
    ctx = mock.patch.multiple(
        at, resolve_scope=mock.Mock(return_value=_Scope()),
        shared_device_ids=mock.Mock(return_value=[]),
    )
    with ctx:
        at._TOOLS_CACHE.clear()
        with mock.patch.multiple(at, **patches) if patches else _null():
            return at.build_tools(7, "company_admin")


class _null:
    def __enter__(self): return None
    def __exit__(self, *a): return False


def _tool(tools, name):
    for t in tools:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not registered; have {[t.name for t in tools]}")


class Registration(unittest.TestCase):
    def setUp(self):
        self.tools = _build()

    def test_alert_tools_are_registered(self):
        _tool(self.tools, "current_alerts")
        _tool(self.tools, "alert_history")

    def test_alert_tools_are_prominent(self):
        # Ordering is the only steer the model gets before reading docstrings.
        names = [t.name for t in self.tools]
        self.assertLess(names.index("current_alerts"), names.index("query_database"))

    def test_latest_sensor_status_accepts_place_first(self):
        tool = _tool(self.tools, "latest_sensor_status")
        params = list(tool.args_schema.model_json_schema()["properties"])
        self.assertEqual(params[0], "place")

    def test_alert_docstrings_route_date_ranges_correctly(self):
        current = _tool(self.tools, "current_alerts").description
        history = _tool(self.tools, "alert_history").description
        self.assertIn("CURRENT STATE", current)
        self.assertIn("alert_history", current)
        self.assertIn("NEVER answer a", history)
        self.assertIn("sensor_master", history)

    def test_resolve_name_docstring_says_it_is_not_an_answer(self):
        desc = _tool(self.tools, "resolve_name").description
        self.assertIn("NOT AN ANSWER", desc)

    def test_latest_sensor_status_docstring_warns_against_limit(self):
        desc = _tool(self.tools, "latest_sensor_status").description
        self.assertIn("Do NOT use `limit` to narrow", desc)


class UnmatchedPlaceRefuses(unittest.TestCase):
    """The single most important behaviour in Stage 4."""

    def _run(self, tool_name, **kwargs):
        unresolved = {"term": "kumbha ofice", "matched": False,
                      "candidates": [], "reason": "no match"}
        with mock.patch.object(at, "catalog_resolve_place", return_value=unresolved), \
             mock.patch.object(at, "get_latest_sensor_status") as status, \
             mock.patch.object(at, "get_active_alarms") as active, \
             mock.patch.object(at, "get_alarm_history") as hist:
            tools = _build()
            out = json.loads(_tool(tools, tool_name).func(place="kumbha ofice", **kwargs))
            return out, (status, active, hist)

    def test_status_refuses_rather_than_widening(self):
        out, (status, _, _) = self._run("latest_sensor_status")
        self.assertFalse(out["matched"])
        self.assertIn("Do NOT fall back to company-wide", out["instruction"])
        status.assert_not_called()

    def test_current_alerts_refuses(self):
        out, (_, active, _) = self._run("current_alerts")
        self.assertFalse(out["matched"])
        active.assert_not_called()

    def test_alert_history_refuses(self):
        out, (_, _, hist) = self._run("alert_history")
        self.assertFalse(out["matched"])
        hist.assert_not_called()


class ScopeBlockIsReported(unittest.TestCase):
    def test_matched_place_reports_here_vs_access(self):
        matched = {"term": "kumbha office", "matched": True, "kind": "location",
                   "name": "Kumbhamela office", "score": 0.95, "location_ids": {10}}
        rows = [{"sensor_id": i, "connectivity_status": "online", "sensor_active": 1}
                for i in range(4)]
        with mock.patch.object(at, "catalog_resolve_place", return_value=matched), \
             mock.patch.object(at, "get_latest_sensor_status", return_value=rows):
            tools = _build()
            out = json.loads(
                _tool(tools, "latest_sensor_status").func(place="kumbha office")
            )
        scope = out["scope"]
        self.assertTrue(scope["filtered"])
        self.assertEqual(scope["sensors_here"], 4)
        # 3 sensor_ids on the fake scope: the answer can now say "4 of 3"-style
        # context rather than presenting whole-access totals unlabelled.
        self.assertEqual(scope["sensors_in_your_access"], 3)
        self.assertEqual(scope["place_matched"]["name"], "Kumbhamela office")

    def test_no_place_still_reports_scope(self):
        with mock.patch.object(at, "get_latest_sensor_status", return_value=[]):
            tools = _build()
            out = json.loads(_tool(tools, "latest_sensor_status").func())
        self.assertFalse(out["scope"]["filtered"])
        self.assertNotIn("place_requested", out["scope"])


if __name__ == "__main__":
    unittest.main()
