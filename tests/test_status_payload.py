"""summarize_sensor_status must hand the model a verdict, not homework.

The bug these pin: the four `effective_*_warning` columns were selected in SQL
and then dropped here before the model ever saw them, so the assistant could
only compare against the critical band - and comparing numbers itself is exactly
the arithmetic the grounding check cannot verify.
"""
from __future__ import annotations

import json
import unittest
from tests import conftest  # noqa: F401

from tools.tool_output import _STATUS_LIMITS, cap_json, summarize_sensor_status


def _sensor(**over):
    row = {
        "sensor_id": 1, "device_id": "50:78:7D:1D:ED:D4", "name": "Toilet1 First Floor",
        "site_name": "Kumbhamela office", "area_name": "First Floor",
        "sensor_active": 1, "connectivity_status": "online",
        "minutes_since_last_reading": 0, "created_at": "2026-09-04 10:00:00",
        "nh3": 1.0, "h2s": 1.0, "co2": 100.0, "ch4": 1.0,
        "effective_nh3_max": 50.0, "effective_h2s_max": 10.0,
        "effective_co2_max": 1000.0, "effective_ch4_max": 20.0,
        "effective_nh3_warning": 25.0, "effective_h2s_warning": 5.0,
        "effective_co2_warning": 500.0, "effective_ch4_warning": 10.0,
    }
    row.update(over)
    return row


class SeverityIsPrecomputed(unittest.TestCase):
    def test_every_sensor_carries_a_severity(self):
        out = summarize_sensor_status([_sensor()])
        sev = out["sensors"][0]["severity"]
        self.assertEqual(sev["worst"], "ok")
        for gas in ("nh3", "h2s", "co2", "ch4"):
            self.assertIn(gas, sev)

    def test_severity_is_present_without_include_limits(self):
        # Unconditional: the model must never be asked to do the comparison.
        out = summarize_sensor_status([_sensor()], include_limits=False)
        self.assertIn("severity", out["sensors"][0])

    def test_warning_and_critical_counts(self):
        out = summarize_sensor_status([
            _sensor(sensor_id=1, nh3=1.0),      # ok
            _sensor(sensor_id=2, nh3=30.0),     # warning
            _sensor(sensor_id=3, nh3=60.0),     # critical
        ])
        self.assertEqual(out["warning_count"], 1)
        self.assertEqual(out["critical_count"], 1)

    def test_sensor_with_no_readings_still_has_a_severity(self):
        # The row comprehension drops None values, so severity is added after it;
        # a missing key here would read as "this sensor was never checked".
        out = summarize_sensor_status(
            [_sensor(nh3=None, h2s=None, co2=None, ch4=None)]
        )
        self.assertEqual(out["sensors"][0]["severity"]["worst"], "unknown")

    def test_warning_bands_configured_is_reported(self):
        row = _sensor()
        del row["effective_co2_warning"]
        out = summarize_sensor_status([row])
        self.assertFalse(out["warning_bands_configured"]["co2"])
        self.assertTrue(out["warning_bands_configured"]["nh3"])

    def test_note_tells_the_model_not_to_recompute(self):
        note = summarize_sensor_status([_sensor()])["note"]
        self.assertIn("do not re-compare", note)
        self.assertIn("warning_bands_configured", note)

    def test_note_warns_counts_are_scoped_to_this_result(self):
        self.assertIn("THIS result", summarize_sensor_status([_sensor()])["note"])


class LimitsExposure(unittest.TestCase):
    def test_all_eight_threshold_columns_are_available(self):
        for gas in ("nh3", "h2s", "co2", "ch4"):
            self.assertIn(f"effective_{gas}_max", _STATUS_LIMITS)
            self.assertIn(f"effective_{gas}_warning", _STATUS_LIMITS)

    def test_limits_only_appear_when_asked(self):
        without = summarize_sensor_status([_sensor()])["sensors"][0]
        with_ = summarize_sensor_status([_sensor()], include_limits=True)["sensors"][0]
        self.assertNotIn("effective_nh3_warning", without)
        self.assertIn("effective_nh3_warning", with_)


class CountsAndEdges(unittest.TestCase):
    def test_empty_input(self):
        out = summarize_sensor_status([])
        self.assertEqual(out["sensor_count"], 0)
        self.assertEqual(out["warning_count"], 0)
        self.assertEqual(out["critical_count"], 0)
        self.assertIsNone(out["newest_reading_minutes_ago"])

    def test_online_offline_counts(self):
        out = summarize_sensor_status([
            _sensor(sensor_id=1, connectivity_status="online"),
            _sensor(sensor_id=2, connectivity_status="offline"),
        ])
        self.assertEqual(out["online_count"], 1)
        self.assertEqual(out["offline_count"], 1)

    def test_payload_stays_well_inside_the_output_cap(self):
        # Nine sensors is the real-world case that once blew the cap and made
        # the assistant say "the list is too long to display".
        rows = [_sensor(sensor_id=i) for i in range(9)]
        text = cap_json(summarize_sensor_status(rows))
        self.assertNotIn('"truncated": true', text)
        payload = json.loads(text)
        self.assertEqual(len(payload["sensors"]), 9)


if __name__ == "__main__":
    unittest.main()
