"""Resolve effective alert thresholds for a sensor row.

Every sensor carries TWO bands per gas - a warning level and a critical level -
resolved sensor override -> tenant ``app_settings`` -> system default. The SQL in
``tools/db_tools.py`` has always selected all eight columns, but only the four
critical ones were ever read, so the warning band was fetched and thrown away.
That is why the assistant reported "no sensors in a warning state" while the
backend's own alarm table held warning rows.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from config import Settings

GASES = ("nh3", "h2s", "co2", "ch4")

OK = "ok"
WARNING = "warning"
CRITICAL = "critical"
UNKNOWN = "unknown"

# Worst-first. Used to reduce per-gas verdicts to one per sensor.
_SEVERITY_ORDER = (CRITICAL, WARNING, OK, UNKNOWN)


def _row_float(row: Mapping[str, Any], key: str) -> Optional[float]:
    val = row.get(key)
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def effective_gas_max(row: Mapping[str, Any], gas: str, settings: Settings) -> float:
    """Critical/max threshold for a gas: sensor -> app_settings -> env default."""
    from_row = _row_float(row, f"effective_{gas}_max")
    if from_row is not None:
        return from_row
    return float(getattr(settings, f"tms_{gas}_max"))


def effective_gas_warning(
    row: Mapping[str, Any], gas: str, settings: Settings
) -> Optional[float]:
    """Warning threshold for a gas: sensor override -> tenant app_settings.

    Deliberately NO env fallback. ``TMS_*_MAX`` configures the CRITICAL band only;
    deriving a warning level from it (say, 80% of critical) would report a band
    the operator never set, as though it were configuration. ``None`` means this
    sensor genuinely has no warning band - the caller surfaces that separately.
    """
    return _row_float(row, f"effective_{gas}_warning")


def effective_gas_thresholds(row: Mapping[str, Any], settings: Settings) -> Dict[str, float]:
    return {gas: effective_gas_max(row, gas, settings) for gas in GASES}


def effective_gas_bands(
    row: Mapping[str, Any], settings: Settings
) -> Dict[str, Dict[str, Optional[float]]]:
    """``{'nh3': {'warning': 25.0, 'critical': 50.0}, ...}``; warning may be None."""
    return {
        gas: {
            "warning": effective_gas_warning(row, gas, settings),
            "critical": effective_gas_max(row, gas, settings),
        }
        for gas in GASES
    }


def classify_gas_severity(row: Mapping[str, Any], settings: Settings) -> Dict[str, str]:
    """Per-gas ``ok`` | ``warning`` | ``critical`` | ``unknown``, plus ``worst``.

    ``unknown`` means exactly one thing: there is no reading for that gas. A gas
    that has a reading but no configured warning level is ``ok`` when it is at or
    below critical - callers report the missing band separately via
    ``warning_bands_configured``, so ``unknown`` never carries two meanings.

    Comparison is strictly ``>`` for both bands, matching the long-standing
    critical rule in :func:`alerts.evaluate_gas_alerts`. A misconfigured sensor
    whose warning level is at or above its critical level has the warning band
    ignored rather than silently inverting the two.
    """
    out: Dict[str, str] = {}
    for gas in GASES:
        reading = _row_float(row, gas)
        if reading is None:
            out[gas] = UNKNOWN
            continue
        critical = effective_gas_max(row, gas, settings)
        warning = effective_gas_warning(row, gas, settings)
        if reading > critical:
            out[gas] = CRITICAL
        elif warning is not None and warning < critical and reading > warning:
            out[gas] = WARNING
        else:
            out[gas] = OK
    out["worst"] = worst_severity(out[gas] for gas in GASES)
    return out


def worst_severity(severities) -> str:
    """Reduce per-gas verdicts to one. ``unknown`` only if nothing else is known."""
    seen = set(severities)
    for level in _SEVERITY_ORDER:
        if level in seen:
            return level
    return UNKNOWN


def effective_water_bands(
    row: Mapping[str, Any], settings: Settings
) -> Dict[str, Optional[float]]:
    """``{'low': 30.0, 'critical': 10.0}`` as a percentage of tank capacity.

    ``sensor_master.water_low_pct`` / ``water_critical_pct`` existed all along and
    nothing read them - every toilet was judged against the single global
    ``TMS_WATER_LOW``, so a tank whose operator had set its own floor was
    evaluated against someone else's number. ``critical`` is None when the sensor
    sets no critical level; there is no env default for it.
    """
    low = _row_float(row, "effective_water_low")
    return {
        "low": float(settings.tms_water_low) if low is None else low,
        "critical": _row_float(row, "effective_water_critical"),
    }


def classify_water_severity(
    row: Mapping[str, Any], settings: Settings
) -> str:
    """``ok`` | ``low`` | ``critical`` | ``unknown`` for the tank level.

    Prefers the percentage; falls back to the raw depth reading only when no
    percentage could be derived, which is what the existing alert code does.
    """
    pct = _row_float(row, "water_tank_pct")
    if pct is None:
        pct = _row_float(row, "water")
        if pct is None:
            return UNKNOWN
    bands = effective_water_bands(row, settings)
    critical = bands["critical"]
    if critical is not None and pct < critical:
        return CRITICAL
    if pct < bands["low"]:
        return "low"
    return OK


def warning_bands_configured(
    rows, settings: Settings
) -> Dict[str, bool]:
    """Per gas: does ANY row in this set have a warning level configured?

    False means the assistant must not imply "nothing is in warning" for that gas -
    it simply cannot tell.
    """
    return {
        gas: any(effective_gas_warning(r, gas, settings) is not None for r in rows)
        for gas in GASES
    }
