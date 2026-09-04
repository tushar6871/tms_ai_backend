"""The alert-over-a-time-range backstop.

The bug this pins: "give me last 2 weeks warnings" was answered from
sensor_master installation dates and passed BOTH grounding layers, because the
dates really were in the evidence. Grounding checks presence, never relevance.

This rule must be narrow. The LLM verifier is deliberately forbidden from judging
relevance (that is what made it reject genuine install dates as "in the future"),
so a broad rule here would resurrect the same false-rejection class.
"""
from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from grounding import deterministic_check

_EVIDENCE = '{"rows": [{"installed_at": "2026-08-21"}], "row_count": 1}'


def _check(query, tools, answer="Two alerts were recorded.", evidence=_EVIDENCE):
    return deterministic_check(
        answer, evidence, tool_calls=tools, is_data_question=True, user_query=query
    )


class Fires(unittest.TestCase):
    """All three conditions hold: alert word + time range + no time-aware tool."""

    def test_the_exact_transcript_question(self):
        v = _check("give me last 2 weeks warnings and critical status of devices",
                   ["latest_sensor_status"])
        self.assertFalse(v.grounded)
        self.assertIn("alert_history", v.reason)

    def test_variants(self):
        for q in (
            "alerts in the last 2 weeks",
            "alarms last month",
            "what warnings since yesterday",
            "critical events this week",
            "any breach in the past 7 days",
        ):
            self.assertFalse(_check(q, ["latest_sensor_status"]).grounded, q)

    def test_no_tools_at_all(self):
        # The pre-existing "no tool was called" rule covers this too; either
        # reason is a correct rejection.
        self.assertFalse(_check("alerts in the last 2 weeks", []).grounded)


class DoesNotFire(unittest.TestCase):
    """False positives here would suppress good answers - the worse failure."""

    def test_the_right_tool_was_called(self):
        for tool in ("alert_history", "current_alerts", "query_database",
                     "gases_by_date", "gases_within_minutes", "gas_series",
                     "water_trend", "cleaner_daily_report"):
            self.assertTrue(
                _check("alerts in the last 2 weeks", [tool]).grounded, tool
            )

    def test_right_tool_among_several(self):
        self.assertTrue(
            _check("alerts last month",
                   ["latest_sensor_status", "resolve_name", "alert_history"]).grounded
        )

    def test_alert_question_with_no_time_range(self):
        # "what is in alarm right now" is answered by current_alerts, but a model
        # that used latest_sensor_status must not be rejected by THIS rule.
        for q in ("which devices are in warning state",
                  "any alerts", "what is critical right now"):
            self.assertTrue(_check(q, ["latest_sensor_status"]).grounded, q)

    def test_time_range_with_no_alert_word(self):
        for q in ("gas readings for the last 2 weeks",
                  "footfall since monday",
                  "cleaner activity last month"):
            self.assertTrue(_check(q, ["latest_sensor_status"]).grounded, q)

    def test_ordinary_questions_are_untouched(self):
        for q in ("which toilets are offline",
                  "how many sensors do I have",
                  "status of devices at kumbha office"):
            self.assertTrue(_check(q, ["latest_sensor_status"]).grounded, q)

    def test_empty_query_never_fires(self):
        self.assertTrue(_check("", ["latest_sensor_status"]).grounded)

    def test_non_data_question_is_exempt(self):
        v = deterministic_check(
            "NH3 is ammonia.", "", tool_calls=[], is_data_question=False,
            user_query="what were the alerts last week",
        )
        self.assertTrue(v.grounded)


class BackwardCompatibility(unittest.TestCase):
    def test_user_query_is_optional(self):
        # Existing callers and tests pass no user_query.
        v = deterministic_check(
            "3 sensors are online.", _EVIDENCE,
            tool_calls=["latest_sensor_status"], is_data_question=True,
        )
        self.assertTrue(v.grounded)


if __name__ == "__main__":
    unittest.main()
