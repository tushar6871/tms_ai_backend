"""Two-band gas severity: ok / warning / critical / unknown.

The bug these pin: `effective_*_warning` was selected in SQL, never read by
thresholds.py, and dropped by tool_output.py before the model saw it - so the
assistant could only ever compare against the critical band and reported "no
sensors in a warning state" while warning rows existed.
"""
from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from config import get_settings
from thresholds import (
    GASES,
    classify_gas_severity,
    effective_gas_bands,
    effective_gas_max,
    effective_gas_warning,
    warning_bands_configured,
    worst_severity,
)


def _row(**over):
    """A sensor row with both bands set and every gas comfortably ok."""
    row = {
        "nh3": 1.0, "h2s": 1.0, "co2": 100.0, "ch4": 1.0,
        "effective_nh3_max": 50.0, "effective_h2s_max": 10.0,
        "effective_co2_max": 1000.0, "effective_ch4_max": 20.0,
        "effective_nh3_warning": 25.0, "effective_h2s_warning": 5.0,
        "effective_co2_warning": 500.0, "effective_ch4_warning": 10.0,
    }
    row.update(over)
    return row


class Resolution(unittest.TestCase):
    def setUp(self):
        self.settings = get_settings()

    def test_sensor_override_wins_for_critical(self):
        self.assertEqual(effective_gas_max(_row(), "nh3", self.settings), 50.0)

    def test_critical_falls_back_to_env_default(self):
        row = _row()
        del row["effective_nh3_max"]
        self.assertEqual(
            effective_gas_max(row, "nh3", self.settings), self.settings.tms_nh3_max
        )

    def test_warning_has_no_env_fallback(self):
        # Deriving a warning band from TMS_*_MAX would report configuration the
        # operator never set.
        row = _row()
        del row["effective_nh3_warning"]
        self.assertIsNone(effective_gas_warning(row, "nh3", self.settings))

    def test_bands_shape(self):
        bands = effective_gas_bands(_row(), self.settings)
        self.assertEqual(set(bands), set(GASES))
        self.assertEqual(bands["nh3"], {"warning": 25.0, "critical": 50.0})

    def test_non_numeric_threshold_is_ignored(self):
        row = _row(effective_nh3_warning="not-a-number")
        self.assertIsNone(effective_gas_warning(row, "nh3", self.settings))


class Classification(unittest.TestCase):
    def setUp(self):
        self.settings = get_settings()

    def test_all_below_warning_is_ok(self):
        sev = classify_gas_severity(_row(), self.settings)
        self.assertEqual(sev["worst"], "ok")
        for gas in GASES:
            self.assertEqual(sev[gas], "ok", gas)

    def test_above_warning_below_critical(self):
        sev = classify_gas_severity(_row(nh3=30.0), self.settings)
        self.assertEqual(sev["nh3"], "warning")
        self.assertEqual(sev["worst"], "warning")

    def test_above_critical(self):
        sev = classify_gas_severity(_row(nh3=60.0), self.settings)
        self.assertEqual(sev["nh3"], "critical")
        self.assertEqual(sev["worst"], "critical")

    def test_critical_outranks_warning_across_gases(self):
        sev = classify_gas_severity(_row(nh3=30.0, h2s=99.0), self.settings)
        self.assertEqual(sev["nh3"], "warning")
        self.assertEqual(sev["h2s"], "critical")
        self.assertEqual(sev["worst"], "critical")

    def test_missing_reading_is_unknown_not_ok(self):
        sev = classify_gas_severity(_row(nh3=None), self.settings)
        self.assertEqual(sev["nh3"], "unknown")
        # One unknown gas must not mask the others.
        self.assertEqual(sev["worst"], "ok")

    def test_all_readings_missing_is_unknown(self):
        sev = classify_gas_severity(
            _row(nh3=None, h2s=None, co2=None, ch4=None), self.settings
        )
        self.assertEqual(sev["worst"], "unknown")

    def test_reading_with_no_warning_band_is_ok_not_unknown(self):
        row = _row(nh3=30.0)
        del row["effective_nh3_warning"]
        sev = classify_gas_severity(row, self.settings)
        self.assertEqual(sev["nh3"], "ok")

    def test_no_warning_band_still_detects_critical(self):
        row = _row(nh3=60.0)
        del row["effective_nh3_warning"]
        self.assertEqual(classify_gas_severity(row, self.settings)["nh3"], "critical")


class BoundariesAndMisconfiguration(unittest.TestCase):
    def setUp(self):
        self.settings = get_settings()

    def test_exactly_at_warning_is_ok(self):
        # Strictly '>', matching the pre-existing critical rule in alerts.py.
        self.assertEqual(
            classify_gas_severity(_row(nh3=25.0), self.settings)["nh3"], "ok"
        )

    def test_exactly_at_critical_is_warning_not_critical(self):
        self.assertEqual(
            classify_gas_severity(_row(nh3=50.0), self.settings)["nh3"], "warning"
        )

    def test_just_over_critical(self):
        self.assertEqual(
            classify_gas_severity(_row(nh3=50.01), self.settings)["nh3"], "critical"
        )

    def test_warning_above_critical_is_ignored(self):
        # A misconfigured sensor must not invert the bands.
        row = _row(nh3=30.0, effective_nh3_warning=80.0, effective_nh3_max=50.0)
        self.assertEqual(classify_gas_severity(row, self.settings)["nh3"], "ok")

    def test_warning_equal_to_critical_is_ignored(self):
        row = _row(nh3=60.0, effective_nh3_warning=50.0, effective_nh3_max=50.0)
        self.assertEqual(classify_gas_severity(row, self.settings)["nh3"], "critical")

    def test_zero_reading_is_ok_not_unknown(self):
        # 0.0 is falsy - a `if not reading` check here would be a real bug.
        self.assertEqual(
            classify_gas_severity(_row(nh3=0.0), self.settings)["nh3"], "ok"
        )

    def test_zero_threshold_is_honoured(self):
        row = _row(nh3=1.0, effective_nh3_warning=0.0, effective_nh3_max=10.0)
        self.assertEqual(classify_gas_severity(row, self.settings)["nh3"], "warning")

    def test_negative_reading_is_ok(self):
        self.assertEqual(
            classify_gas_severity(_row(nh3=-1.0), self.settings)["nh3"], "ok"
        )

    def test_string_reading_is_coerced(self):
        self.assertEqual(
            classify_gas_severity(_row(nh3="30.0"), self.settings)["nh3"], "warning"
        )

    def test_garbage_reading_is_unknown(self):
        self.assertEqual(
            classify_gas_severity(_row(nh3="n/a"), self.settings)["nh3"], "unknown"
        )

    def test_empty_row(self):
        sev = classify_gas_severity({}, get_settings())
        self.assertEqual(sev["worst"], "unknown")


class WorstAndConfigured(unittest.TestCase):
    def test_worst_severity_precedence(self):
        self.assertEqual(worst_severity(["ok", "warning", "critical"]), "critical")
        self.assertEqual(worst_severity(["ok", "warning", "unknown"]), "warning")
        self.assertEqual(worst_severity(["ok", "unknown"]), "ok")
        self.assertEqual(worst_severity(["unknown"]), "unknown")
        self.assertEqual(worst_severity([]), "unknown")

    def test_warning_bands_configured(self):
        settings = get_settings()
        bare = _row()
        del bare["effective_co2_warning"]
        out = warning_bands_configured([bare], settings)
        self.assertTrue(out["nh3"])
        self.assertFalse(out["co2"])

    def test_configured_is_true_if_any_row_has_it(self):
        settings = get_settings()
        bare = _row()
        del bare["effective_co2_warning"]
        out = warning_bands_configured([bare, _row()], settings)
        self.assertTrue(out["co2"])

    def test_no_rows(self):
        out = warning_bands_configured([], get_settings())
        self.assertFalse(any(out.values()))


if __name__ == "__main__":
    unittest.main()


class WaterBands(unittest.TestCase):
    """sensor_master.water_low_pct / water_critical_pct were never read.

    Every toilet was judged against the single global TMS_WATER_LOW, so a tank
    whose operator had configured its own floor was evaluated against someone
    else's number.
    """

    def setUp(self):
        from thresholds import classify_water_severity, effective_water_bands
        self.settings = get_settings()
        self.bands = effective_water_bands
        self.classify = classify_water_severity

    def _row(self, **over):
        row = {"water_tank_pct": 70.0}
        row.update(over)
        return row

    def test_sensor_override_wins(self):
        b = self.bands(self._row(effective_water_low=45.0), self.settings)
        self.assertEqual(b["low"], 45.0)

    def test_falls_back_to_env_default(self):
        b = self.bands(self._row(), self.settings)
        self.assertEqual(b["low"], float(self.settings.tms_water_low))

    def test_critical_has_no_default(self):
        self.assertIsNone(self.bands(self._row(), self.settings)["critical"])

    def test_ok_above_low(self):
        self.assertEqual(self.classify(self._row(water_tank_pct=70.0), self.settings), "ok")

    def test_low_uses_the_sensor_band_not_the_global_one(self):
        # 40% is fine against the global default (30) but low for this sensor.
        row = self._row(water_tank_pct=40.0, effective_water_low=45.0)
        self.assertEqual(self.classify(row, self.settings), "low")

    def test_critical_outranks_low(self):
        row = self._row(water_tank_pct=5.0, effective_water_low=30.0,
                        effective_water_critical=10.0)
        self.assertEqual(self.classify(row, self.settings), "critical")

    def test_between_critical_and_low_is_low(self):
        row = self._row(water_tank_pct=20.0, effective_water_low=30.0,
                        effective_water_critical=10.0)
        self.assertEqual(self.classify(row, self.settings), "low")

    def test_exactly_at_the_limit_is_ok(self):
        row = self._row(water_tank_pct=30.0, effective_water_low=30.0)
        self.assertEqual(self.classify(row, self.settings), "ok")

    def test_falls_back_to_raw_depth_when_no_percentage(self):
        row = {"water": 5.0, "effective_water_low": 30.0}
        self.assertEqual(self.classify(row, self.settings), "low")

    def test_no_reading_is_unknown(self):
        self.assertEqual(self.classify({}, self.settings), "unknown")

    def test_zero_percent_is_not_unknown(self):
        row = self._row(water_tank_pct=0.0, effective_water_low=30.0)
        self.assertEqual(self.classify(row, self.settings), "low")
