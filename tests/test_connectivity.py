from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from config import get_settings
from tools.db_tools import get_latest_sensor_status


class ConnectivityFieldsTests(unittest.TestCase):
    def test_latest_sensor_status_includes_connectivity(self):
        rows = get_latest_sensor_status(limit=5)
        if not rows:
            self.skipTest("no active sensors in database")
        for row in rows:
            self.assertIn("connectivity_status", row)
            self.assertIn(row["connectivity_status"], {"online", "offline"})

    def test_stale_reading_is_offline(self):
        rows = get_latest_sensor_status(limit=100)
        for row in rows:
            mins = row.get("minutes_since_last_reading")
            status = row.get("connectivity_status")
            threshold = row.get("effective_offline_threshold_minutes")
            if threshold is None:
                threshold = get_settings().tms_sensor_offline_minutes
            threshold = int(threshold)
            if mins is None:
                self.assertEqual(status, "offline")
            elif int(mins) == threshold:
                # TIMESTAMPDIFF(MINUTE, ...) truncates, but the online/offline SQL
                # compares at second precision: a reading 15m40s old reports
                # mins=15 against a 15-minute window yet is genuinely offline.
                # Exactly at the boundary either verdict is correct.
                self.assertIn(status, {"online", "offline"})
            elif int(mins) > threshold:
                self.assertEqual(status, "offline")
            else:
                self.assertEqual(status, "online")


if __name__ == "__main__":
    unittest.main()
