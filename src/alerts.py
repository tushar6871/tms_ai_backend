from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agents.analytics import water_drop_analysis
from config import Settings
from thresholds import (GASES, classify_gas_severity, classify_water_severity,
                        effective_gas_bands, effective_gas_thresholds,
                        effective_water_bands)


@dataclass
class AlertExcelRow:
    toilet_id: str
    sensor_id: str
    normal: str
    alert: str


def _f(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def evaluate_water_alerts(
    latest_rows: List[Dict[str, Any]],
    water_histories: Dict[str, List[Dict[str, Any]]],
    settings: Settings,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Per-toilet water status: low level + rapid drop; footfall stress combined."""
    rows_out: List[Dict[str, Any]] = []
    chat_lines: List[str] = []
    for row in latest_rows:
        did = str(row.get("device_id") or "")
        sid = str(row.get("sensor_id") or "")
        if not did:
            continue
        w = row.get("water")
        w_pct = row.get("water_tank_pct")
        wv = _f(w)
        wp = _f(w_pct) if w_pct is not None else None
        foot = _f(row.get("person_count"))
        hist = water_histories.get(did, [])
        wa = water_drop_analysis(hist, rapid_drop_threshold=settings.tms_water_rapid_drop)
        rapid = bool(wa.get("rapid_drop"))
        # Per-sensor bands, falling back to the global default. Previously every
        # toilet was judged against settings.tms_water_low alone, so a tank with
        # its own configured floor was evaluated against someone else's number.
        bands = effective_water_bands(row, settings)
        water_severity = classify_water_severity(row, settings)
        low_limit = bands["low"]
        crit_limit = bands["critical"]
        low = water_severity in ("low", "critical")
        stress = rapid and foot >= settings.tms_high_footfall

        alert_bits: List[str] = []
        if low:
            label = "CRITICAL WATER" if water_severity == "critical" else "LOW WATER"
            limit = crit_limit if water_severity == "critical" else low_limit
            if w_pct is not None and wp is not None:
                alert_bits.append(f"{label} ({wp:.1f}% < {limit:g}%)")
            else:
                alert_bits.append(f"{label} ({wv:.1f} < {limit:g})")
        if rapid:
            alert_bits.append(
                f"RAPID DROP (Δ≈{wa.get('delta_5_points', 0)} vs recent readings)"
            )
        if stress:
            alert_bits.append(f"FOOTFALL STRESS: {foot:.0f} visitors with falling water")

        if not alert_bits:
            if w_pct is not None and wp is not None:
                normal_txt = (
                    f"Water {wp:.1f}% (raw {wv:.1f}), no rapid drop vs recent window "
                    f"(thr {settings.tms_water_rapid_drop})"
                )
            else:
                normal_txt = (
                    f"Water {wv:.1f}, no rapid drop vs recent window (thr {settings.tms_water_rapid_drop})"
                )
            alert_txt = "OK"
        else:
            normal_txt = "Outside expected band - see alert"
            alert_txt = "; ".join(alert_bits)

        rows_out.append(
            {
                "toilet_id": did,
                "sensor_id": sid,
                "normal": normal_txt,
                "alert": alert_txt,
            }
        )
        if alert_txt != "OK":
            chat_lines.append(f"{did} (sensor {sid}): {alert_txt}")

    return rows_out, chat_lines


_GAS_DECIMALS = {"nh3": 1, "h2s": 1, "co2": 0, "ch4": 1}


def evaluate_gas_alerts(
    latest_rows: List[Dict[str, Any]],
    settings: Settings,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Per-sensor gas verdicts across BOTH bands.

    Previously only the critical band was checked, so a sensor sitting above its
    warning level reported "OK" here while the backend's alarm table held a
    Warning row for it.

    The ``(rows_out, chat_lines)`` shape and the four row keys are unchanged:
    ``excel_export`` reads ``toilet_id``/``sensor_id``/``normal``/``alert`` and
    highlights on ``alert != "OK"``, and ``reporting`` consumes the chat lines.
    ``severity`` and ``worst_severity`` are additive.
    """
    rows_out: List[Dict[str, Any]] = []
    chat_lines: List[str] = []
    for row in latest_rows:
        did = str(row.get("device_id") or "")
        sid = str(row.get("sensor_id") or "")
        if not did:
            continue
        severity = classify_gas_severity(row, settings)
        bands = effective_gas_bands(row, settings)

        criticals: List[str] = []
        warnings: List[str] = []
        for gas in GASES:
            level = severity[gas]
            if level not in ("warning", "critical"):
                continue
            reading = _f(row.get(gas))
            dp = _GAS_DECIMALS[gas]
            limit = bands[gas]["critical"] if level == "critical" else bands[gas]["warning"]
            text = f"{gas.upper()} {reading:.{dp}f} > {limit:.0f}"
            (criticals if level == "critical" else warnings).append(text)

        parts: List[str] = []
        if criticals:
            parts.append("CRITICAL: " + "; ".join(criticals))
        if warnings:
            parts.append("WARNING: " + "; ".join(warnings))

        worst = severity["worst"]
        if worst == "critical":
            normal_txt = "One or more gases above the critical threshold"
        elif worst == "warning":
            normal_txt = "One or more gases above the warning threshold"
        elif worst == "unknown":
            normal_txt = "No gas readings available for this sensor"
        else:
            normal_txt = "All sampled gases within configured limits"

        alert_txt = " | ".join(parts) if parts else "OK"
        rows_out.append(
            {
                "toilet_id": did,
                "sensor_id": sid,
                "normal": normal_txt,
                "alert": alert_txt,
                "severity": severity,
                "worst_severity": worst,
            }
        )
        if parts:
            label = "GAS CRITICAL" if criticals else "GAS WARNING"
            chat_lines.append(f"{did} (sensor {sid}): {label} - {alert_txt}")
    return rows_out, chat_lines
