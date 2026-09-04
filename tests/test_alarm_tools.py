"""Alarm message rendering, scoping and payload shaping.

No database is touched: the query builders are exercised through their SQL/param
output and the summarisers through fake rows.
"""
from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from tools.alarm_tools import (
    _alarm_scope_clause,
    _place_clause,
    _severity_clause,
    describe_alarm_threshold,
    render_alarm_message,
    summarize_active_alarms,
    summarize_alarm_history,
)


class _Scope:
    """Minimal stand-in for UserScope - only what the clause builders read."""

    def __init__(self, unrestricted=False, grants=None):
        self.unrestricted = unrestricted
        self.grants = grants if grants is not None else {}


class RenderAlarmMessage(unittest.TestCase):
    """The two strings from the reported transcript, plus their neighbours."""

    def test_drops_contradictory_trailing_label(self):
        # "(Warning) - Normal (CH4)" says two opposite things at once.
        out = render_alarm_message("CH4: 4.0ppm (Warning) - Normal (CH4)", "WARNING")
        self.assertNotIn("Normal", out)
        self.assertIn("CH4", out)
        self.assertIn("4.0", out)
        self.assertIn("warning", out.lower())

    def test_fresh_air_label_is_dropped(self):
        # 418 ppm CO2 is ordinary outdoor air; "Fresh air" contradicts "Warning".
        out = render_alarm_message("CO2: 418.1 ppm (Warning) - Fresh air (CO2)", "WARNING")
        self.assertNotIn("Fresh air", out)
        self.assertIn("418", out)

    def test_co2_is_rendered_as_whole_ppm(self):
        out = render_alarm_message("CO2: 418.1 ppm (Warning)", "WARNING")
        self.assertIn("418 ppm", out)
        self.assertNotIn("418.1", out)

    def test_other_gases_keep_one_decimal(self):
        self.assertIn("4.0 ppm", render_alarm_message("CH4: 4.0ppm (Warning)", "WARNING"))

    def test_multiple_measurements(self):
        out = render_alarm_message(
            "CO2: 418.1 ppm (Warning) - Fresh air (CO2), CH4: 4.1 ppm (Warning) - Normal (CH4)",
            "WARNING",
        )
        self.assertIn("CO2", out)
        self.assertIn("CH4", out)
        self.assertNotIn("Normal", out)
        self.assertNotIn("Fresh air", out)

    def test_normal_band_falls_back_to_row_severity(self):
        # A "(Normal)" band inside a CRITICAL row is the contradiction itself.
        out = render_alarm_message("H2S: 9.0 ppm (Normal)", "CRITICAL")
        self.assertIn("critical", out.lower())

    def test_unparseable_message_is_returned_intact(self):
        # Never invent structure that is not in the data.
        for text in ("Device stopped reporting", "OFFLINE", "sensor fault: board 3"):
            self.assertEqual(render_alarm_message(text, "WARNING"), text)

    def test_empty_and_none(self):
        self.assertEqual(render_alarm_message(None), "")
        self.assertEqual(render_alarm_message(""), "")
        self.assertEqual(render_alarm_message("   "), "")

    def test_no_severity_given(self):
        out = render_alarm_message("NH3: 30.0 ppm")
        self.assertIn("NH3", out)
        self.assertIn("30.0", out)

    def test_negative_and_zero_values(self):
        self.assertIn("0.0", render_alarm_message("CH4: 0.0 ppm (Warning)", "WARNING"))
        self.assertIn("-1.0", render_alarm_message("CH4: -1.0 ppm (Warning)", "WARNING"))

    def test_water_percentage_unit(self):
        out = render_alarm_message("WATER: 12.5 % (Critical)", "CRITICAL")
        self.assertIn("WATER", out)
        self.assertIn("12.5", out)

    def test_case_insensitive_gas_names(self):
        self.assertIn("NH3", render_alarm_message("nh3: 30.0 ppm (warning)", "WARNING"))

    def test_informative_label_is_KEPT(self):
        # "Dirty toilet" agrees with the Warning and is what the operator needs
        # to act on. Only labels asserting normality are contradictory.
        out = render_alarm_message("H2S: 4.0 ppm (Warning) - Dirty toilet (H2S)", "WARNING")
        self.assertIn("Dirty toilet", out)
        self.assertIn("4.0", out)

    def test_benign_label_survives_a_non_alarming_row(self):
        # Nothing contradicts on an INFO row, so nothing is dropped.
        out = render_alarm_message("H2S: 4.0 ppm (Info) - Normal (H2S)", "INFO")
        self.assertIn("Normal", out)

    def test_mixed_labels_keep_only_the_informative_one(self):
        out = render_alarm_message(
            "CO2: 418.1 ppm (Warning) - Fresh air (CO2), "
            "H2S: 9.0 ppm (Warning) - Dirty toilet (H2S)",
            "WARNING",
        )
        self.assertNotIn("Fresh air", out)
        self.assertIn("Dirty toilet", out)


class DescribeThreshold(unittest.TestCase):
    def test_both_bands(self):
        self.assertEqual(
            describe_alarm_threshold("nh3", 25, 50), "warning limit 25, critical 50"
        )

    def test_partial_and_empty(self):
        self.assertEqual(describe_alarm_threshold("nh3", None, 50), "critical 50")
        self.assertEqual(describe_alarm_threshold("nh3", None, None), "")

    def test_garbage_is_skipped_not_raised(self):
        self.assertEqual(describe_alarm_threshold("nh3", "n/a", 50), "critical 50")


class AlarmScoping(unittest.TestCase):
    """The RBAC half: an area-granted user must not see the whole tenant."""

    def test_unrestricted_gets_no_filter(self):
        sql, params = _alarm_scope_clause(_Scope(unrestricted=True))
        self.assertEqual(sql, "")
        self.assertEqual(params, ())

    def test_none_scope_gets_no_filter(self):
        self.assertEqual(_alarm_scope_clause(None), ("", ()))

    def test_empty_grants_fail_closed(self):
        # The dangerous default: an empty grant set must mean "nothing", never
        # "no filter".
        sql, params = _alarm_scope_clause(_Scope(grants={}))
        self.assertIn("1=0", sql)
        self.assertEqual(params, ())

    def test_missing_grants_attribute_fails_closed(self):
        sql, _ = _alarm_scope_clause(_Scope(grants=None))
        self.assertIn("1=0", sql)

    def test_area_grant_filters_by_area_not_company(self):
        sql, params = _alarm_scope_clause(_Scope(grants={"area": {20}}))
        self.assertIn("a2.id IN (%s)", sql)
        self.assertNotIn("ol2.company_id", sql)
        self.assertEqual(params, (20,))

    def test_company_grant_uses_company_column(self):
        sql, params = _alarm_scope_clause(_Scope(grants={"company": {4}}))
        self.assertIn("ol2.company_id IN (%s)", sql)
        self.assertEqual(params, (4,))

    def test_mixed_grants_are_ored(self):
        sql, params = _alarm_scope_clause(
            _Scope(grants={"location": {10, 11}, "toilet": {30}})
        )
        self.assertIn(" OR ", sql)
        self.assertEqual(params, (10, 11, 30))

    def test_params_are_ordered_to_match_placeholders(self):
        sql, params = _alarm_scope_clause(
            _Scope(grants={"company": {1}, "location": {2}, "area": {3}, "toilet": {4}})
        )
        self.assertEqual(sql.count("%s"), len(params))
        self.assertEqual(params, (1, 2, 3, 4))

    def test_alias_is_honoured(self):
        sql, _ = _alarm_scope_clause(_Scope(grants={"area": {1}}), alias="ha")
        self.assertIn("ha.toilet_id IN", sql)


class PlaceAndSeverityClauses(unittest.TestCase):
    def test_unmatched_place_adds_nothing(self):
        self.assertEqual(_place_clause({"matched": False}), ("", ()))
        self.assertEqual(_place_clause(None), ("", ()))

    def test_matched_location(self):
        sql, params = _place_clause({"matched": True, "location_ids": {10}})
        self.assertIn("ol3.id IN (%s)", sql)
        self.assertEqual(params, (10,))

    def test_matched_but_no_ids_adds_nothing(self):
        self.assertEqual(_place_clause({"matched": True}), ("", ()))

    def test_severity_clause(self):
        sql, params = _severity_clause("warning")
        self.assertIn("UPPER(aa.severity) = UPPER(%s)", sql)
        self.assertEqual(params, ("warning",))

    def test_blank_severity_adds_nothing(self):
        self.assertEqual(_severity_clause(""), ("", ()))
        self.assertEqual(_severity_clause("   "), ("", ()))


def _alarm_row(**over):
    row = {
        "toilet_id": 3, "toilet_name": "Z1 T2", "toilet_name_db": "Toilet1 First Floor",
        "zone": "First Floor", "area_name": "First Floor",
        "site_name": "Kumbhamela office", "alarm_location": "Kumbhamela office",
        "device_id": "50:78:7D:1D:ED:D4", "alarm_type": "GAS_CH4",
        "severity": "WARNING", "status": "OPEN",
        "message": "CH4: 4.0ppm (Warning) - Normal (CH4)",
        "triggered_at": "2026-09-02 19:38:43", "open_for_minutes": 412,
        "acknowledged_at": None,
    }
    row.update(over)
    return row


class ActiveSummary(unittest.TestCase):
    def test_leads_with_the_human_name_not_the_mac(self):
        out = summarize_active_alarms([_alarm_row()])
        self.assertEqual(out["alerts"][0]["toilet"], "Toilet1 First Floor")
        self.assertNotIn("50:78", str(out["alerts"][0]["toilet"]))

    def test_falls_back_to_stored_name_then_to_toilet_id(self):
        out = summarize_active_alarms([_alarm_row(toilet_name_db=None)])
        self.assertEqual(out["alerts"][0]["toilet"], "Z1 T2")
        out = summarize_active_alarms(
            [_alarm_row(toilet_name_db=None, toilet_name=None)]
        )
        self.assertEqual(out["alerts"][0]["toilet"], "toilet 3")

    def test_never_falls_back_to_the_mac(self):
        out = summarize_active_alarms(
            [_alarm_row(toilet_name_db=None, toilet_name=None, toilet_id=None)]
        )
        self.assertNotIn("50:78", out["alerts"][0]["toilet"])

    def test_raw_message_is_preserved(self):
        out = summarize_active_alarms([_alarm_row()])
        self.assertEqual(out["alerts"][0]["raw_message"],
                         "CH4: 4.0ppm (Warning) - Normal (CH4)")
        self.assertNotEqual(out["alerts"][0]["message"],
                            out["alerts"][0]["raw_message"])

    def test_counts(self):
        out = summarize_active_alarms(
            [_alarm_row(), _alarm_row(severity="CRITICAL"),
             _alarm_row(acknowledged_at="2026-09-02 20:00:00")]
        )
        self.assertEqual(out["alert_count"], 3)
        self.assertEqual(out["by_severity"], {"WARNING": 2, "CRITICAL": 1})
        self.assertEqual(out["unacknowledged_count"], 2)

    def test_empty_is_a_real_answer(self):
        out = summarize_active_alarms([])
        self.assertEqual(out["alert_count"], 0)
        self.assertEqual(out["alerts"], [])
        self.assertIn("empty list is a real answer", out["note"])

    def test_note_warns_current_state_not_a_log(self):
        self.assertIn("CURRENT STATE", summarize_active_alarms([])["note"])

    def test_scope_block_is_carried_through(self):
        block = {"place_requested": "kumbha office", "sensors_here": 4}
        self.assertEqual(summarize_active_alarms([], block)["scope"], block)

    def test_severity_is_uppercased(self):
        out = summarize_active_alarms([_alarm_row(severity="warning")])
        self.assertEqual(out["alerts"][0]["severity"], "WARNING")


class HistorySummary(unittest.TestCase):
    def _rows(self):
        return [
            {**_alarm_row(), "state": "cleared", "cleared_at": "2026-09-02 21:00:00",
             "clear_reason": "AUTO", "duration_minutes": 60},
            {**_alarm_row(), "state": "cleared", "cleared_at": "2026-09-03 10:00:00",
             "clear_reason": "MANUAL", "duration_minutes": 120},
            {**_alarm_row(), "state": "open", "cleared_at": None,
             "clear_reason": None, "duration_minutes": 400},
        ]

    def test_open_and_cleared_are_counted_separately(self):
        out = summarize_alarm_history(self._rows(), 14)
        self.assertEqual(out["alert_count"], 3)
        self.assertEqual(out["open_now"], 1)
        self.assertEqual(out["cleared_in_window"], 2)

    def test_mean_time_to_clear_ignores_open_rows(self):
        # (60 + 120) / 2 = 90; the open row's 400 must not be averaged in.
        self.assertEqual(summarize_alarm_history(self._rows(), 14)
                         ["mean_time_to_clear_minutes"], 90)

    def test_mean_is_none_when_nothing_cleared(self):
        rows = [r for r in self._rows() if r["state"] == "open"]
        self.assertIsNone(
            summarize_alarm_history(rows, 14)["mean_time_to_clear_minutes"]
        )

    def test_window_is_reported(self):
        self.assertEqual(summarize_alarm_history([], 14)["window"]["days_back"], 14)

    def test_note_routes_away_from_sensor_master(self):
        self.assertIn("sensor_master installation", summarize_alarm_history([], 14)["note"])

    def test_empty(self):
        out = summarize_alarm_history([], 7)
        self.assertEqual(out["alert_count"], 0)
        self.assertEqual(out["open_now"], 0)


if __name__ == "__main__":
    unittest.main()
