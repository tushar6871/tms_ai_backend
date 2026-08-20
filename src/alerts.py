from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agents.analytics import water_drop_analysis
from config import Settings
from thresholds import effective_gas_thresholds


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
        low = (w_pct is not None and wp is not None and wp < settings.tms_water_low) or (
            w_pct is None and w is not None and wv < settings.tms_water_low
        )
        stress = rapid and foot >= settings.tms_high_footfall

        alert_bits: List[str] = []
        if low:
            if w_pct is not None and wp is not None:
                alert_bits.append(f"LOW WATER ({wp:.1f}% < {settings.tms_water_low}%)")
            else:
                alert_bits.append(f"LOW WATER ({wv:.1f} < {settings.tms_water_low})")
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


def evaluate_gas_alerts(
    latest_rows: List[Dict[str, Any]],
    settings: Settings,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    rows_out: List[Dict[str, Any]] = []
    chat_lines: List[str] = []
    for row in latest_rows:
        did = str(row.get("device_id") or "")
        sid = str(row.get("sensor_id") or "")
        if not did:
            continue
        nh3, h2s, co2, ch4 = _f(row.get("nh3")), _f(row.get("h2s")), _f(row.get("co2")), _f(row.get("ch4"))
        limits = effective_gas_thresholds(row, settings)
        breaches: List[str] = []
        if nh3 > limits["nh3"]:
            breaches.append(f"NH3 {nh3:.1f} > {limits['nh3']:.0f}")
        if h2s > limits["h2s"]:
            breaches.append(f"H2S {h2s:.1f} > {limits['h2s']:.0f}")
        if co2 > limits["co2"]:
            breaches.append(f"CO2 {co2:.0f} > {limits['co2']:.0f}")
        if ch4 > limits["ch4"]:
            breaches.append(f"CH4 {ch4:.1f} > {limits['ch4']:.0f}")

        normal_txt = (
            "All sampled gases within configured limits"
            if not breaches
            else "One or more gases above threshold"
        )
        alert_txt = "; ".join(breaches) if breaches else "OK"
        rows_out.append(
            {
                "toilet_id": did,
                "sensor_id": sid,
                "normal": normal_txt,
                "alert": alert_txt,
            }
        )
        if breaches:
            chat_lines.append(f"{did} (sensor {sid}): GAS - {alert_txt}")
    return rows_out, chat_lines
