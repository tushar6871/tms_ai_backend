"""Resolve effective alert thresholds for a sensor row."""
from __future__ import annotations

from typing import Any, Dict, Mapping

from config import Settings


def _row_float(row: Mapping[str, Any], key: str) -> float | None:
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


def effective_gas_thresholds(row: Mapping[str, Any], settings: Settings) -> Dict[str, float]:
    return {
        "nh3": effective_gas_max(row, "nh3", settings),
        "h2s": effective_gas_max(row, "h2s", settings),
        "co2": effective_gas_max(row, "co2", settings),
        "ch4": effective_gas_max(row, "ch4", settings),
    }
