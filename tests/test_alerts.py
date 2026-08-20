from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from alerts import evaluate_water_alerts, evaluate_gas_alerts
from config import get_settings


class WaterAlertTests(unittest.TestCase):
    def setUp(self):
        self.settings = get_settings()

    def test_low_water_pct_triggers_alert(self):
        row = {
            "device_id": "dev1",
            "sensor_id": "s1",
            "water": 5.0,
            "water_tank_pct": 10.0,  # below TMS_WATER_LOW default 30
            "person_count": 0,
        }
        out, chat = evaluate_water_alerts([row], {}, self.settings)
        self.assertEqual(len(out), 1)
        self.assertIn("LOW WATER", out[0]["alert"])
        self.assertIn("10.0%", out[0]["alert"])
        self.assertTrue(any("LOW WATER" in c for c in chat))

    def test_healthy_pct_reports_ok(self):
        row = {
            "device_id": "dev2",
            "sensor_id": "s2",
            "water": 90.0,
            "water_tank_pct": 70.0,
            "person_count": 0,
        }
        out, chat = evaluate_water_alerts([row], {}, self.settings)
        self.assertEqual(out[0]["alert"], "OK")
        self.assertIn("70.0%", out[0]["normal"])
        self.assertEqual(chat, [])

    def test_falls_back_to_raw_water_when_pct_missing(self):
        row = {
            "device_id": "dev3",
            "sensor_id": "s3",
            "water": 5.0,
            "water_tank_pct": None,
            "person_count": 0,
        }
        out, _ = evaluate_water_alerts([row], {}, self.settings)
        self.assertIn("LOW WATER", out[0]["alert"])


class GasAlertTests(unittest.TestCase):
    def setUp(self):
        self.settings = get_settings()

    def test_ok_when_below_thresholds(self):
        row = {"device_id": "d", "sensor_id": "s", "nh3": 1, "h2s": 0, "co2": 400, "ch4": 1}
        out, chat = evaluate_gas_alerts([row], self.settings)
        self.assertEqual(out[0]["alert"], "OK")
        self.assertEqual(chat, [])

    def test_breach_concatenates_messages(self):
        row = {
            "device_id": "d",
            "sensor_id": "s",
            "nh3": self.settings.tms_nh3_max + 1,
            "h2s": self.settings.tms_h2s_max + 1,
            "co2": 100,
            "ch4": 1,
        }
        out, chat = evaluate_gas_alerts([row], self.settings)
        self.assertIn("NH3", out[0]["alert"])
        self.assertIn("H2S", out[0]["alert"])
        self.assertTrue(chat)

    def test_uses_sensor_specific_gas_thresholds(self):
        row = {
            "device_id": "d",
            "sensor_id": "s",
            "nh3": 12,
            "h2s": 0,
            "co2": 100,
            "ch4": 1,
            "effective_nh3_max": 10,
            "effective_h2s_max": 5,
            "effective_co2_max": 2000,
            "effective_ch4_max": 100,
        }
        out, chat = evaluate_gas_alerts([row], self.settings)
        self.assertIn("NH3 12.0 > 10", out[0]["alert"])
        self.assertTrue(chat)


if __name__ == "__main__":
    unittest.main()
