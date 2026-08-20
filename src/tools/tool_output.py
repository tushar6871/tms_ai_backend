"""Compact tool payloads so LLM context stays within token limits."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from config import get_settings


def _f(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _avg(rows: List[Dict[str, Any]], field: str) -> Optional[float]:
    vals = [_f(r.get(field)) for r in rows]
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def cap_json(obj: Any, max_chars: Optional[int] = None) -> str:
    """Serialize to JSON and truncate with a note if too large for the LLM."""
    limit = max_chars if max_chars is not None else get_settings().tms_tool_output_max_chars
    text = json.dumps(obj, default=str, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return json.dumps(
        {
            "truncated": True,
            "original_chars": len(text),
            "preview": text[: max(500, limit // 2)],
            "note": "Output was truncated to stay within token limits. "
            "Use a narrower query, one device, or aggregated SQL.",
        },
        ensure_ascii=False,
    )


def summarize_gases_rows(
    rows: List[Dict[str, Any]],
    *,
    report_date: Optional[str] = None,
    window_minutes: Optional[int] = None,
    max_devices: Optional[int] = None,
) -> Dict[str, Any]:
    """Collapse many raw gas rows into one summary per device (latest + averages)."""
    max_devices = max_devices if max_devices is not None else get_settings().tms_gases_max_devices
    if not rows:
        out: Dict[str, Any] = {"total_readings": 0, "device_count": 0, "devices": []}
        if report_date:
            out["report_date"] = report_date
        if window_minutes is not None:
            out["window_minutes"] = window_minutes
        return out

    by_device: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        did = str(r.get("device_id") or "")
        if did:
            by_device.setdefault(did, []).append(r)

    devices: List[Dict[str, Any]] = []
    for did, dev_rows in sorted(by_device.items()):
        dev_rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        latest = dev_rows[0]
        devices.append(
            {
                "device_id": did,
                "name": latest.get("name"),
                "location": latest.get("location"),
                "zone": latest.get("zone"),
                "reading_count": latest.get("reading_count") or len(dev_rows),
                "latest": {
                    "created_at": str(latest.get("created_at") or ""),
                    "nh3": latest.get("nh3"),
                    "h2s": latest.get("h2s"),
                    "co2": latest.get("co2"),
                    "ch4": latest.get("ch4"),
                    "water_tank_pct": latest.get("water_tank_pct"),
                    "water_raw": latest.get("water"),
                    "person_count": latest.get("person_count"),
                },
                "avg_nh3": latest.get("avg_nh3") if latest.get("avg_nh3") is not None else _avg(dev_rows, "nh3"),
                "avg_h2s": latest.get("avg_h2s") if latest.get("avg_h2s") is not None else _avg(dev_rows, "h2s"),
                "avg_co2": latest.get("avg_co2") if latest.get("avg_co2") is not None else _avg(dev_rows, "co2"),
                "avg_ch4": latest.get("avg_ch4") if latest.get("avg_ch4") is not None else _avg(dev_rows, "ch4"),
            }
        )

    omitted = 0
    if len(devices) > max_devices:
        omitted = len(devices) - max_devices
        devices = devices[:max_devices]

    out = {
        "total_readings": len(rows),
        "device_count": len(devices),
        "devices": devices,
        "note": "Per-device summary (latest reading + day/window averages). Raw rows omitted.",
    }
    if omitted:
        out["devices_omitted"] = omitted
        out["note"] += f" Showing first {max_devices} devices; {omitted} more omitted."
    if report_date:
        out["report_date"] = report_date
    if window_minutes is not None:
        out["window_minutes"] = window_minutes
    return out


def trim_series(rows: List[Dict[str, Any]], max_points: int | None = None) -> Dict[str, Any]:
    """Return the newest N points from a time series."""
    if max_points is None:
        max_points = get_settings().tms_series_max_points
    if not rows:
        return {"points": 0, "rows": []}
    trimmed = rows[:max_points]
    return {
        "points": len(trimmed),
        "total_available": len(rows),
        "truncated": len(rows) > max_points,
        "rows": trimmed,
    }


# latest_sensor_status returns ~35 columns per sensor (~990 chars). Nine sensors
# blew past the output cap, so the model reported "the list is too long to
# display" for a nine-item list. Listings need identity + state, not every
# threshold column; ask about one device to get the rest.
_STATUS_CORE = (
    "sensor_id", "device_id", "name", "location", "zone", "ward",
    "sensor_active", "connectivity_status", "minutes_since_last_reading",
    "created_at",
)
_STATUS_READINGS = ("nh3", "h2s", "co2", "ch4", "water_tank_pct", "person_count")
_STATUS_LIMITS = ("effective_nh3_max", "effective_h2s_max",
                  "effective_co2_max", "effective_ch4_max")


def summarize_sensor_status(
    rows: List[Dict[str, Any]],
    *,
    include_limits: bool = False,
) -> Dict[str, Any]:
    """Compact one row per sensor: who it is, whether it is reporting, latest values."""
    keep = list(_STATUS_CORE) + list(_STATUS_READINGS)
    if include_limits:
        keep += list(_STATUS_LIMITS)

    out: List[Dict[str, Any]] = []
    for r in rows:
        item = {k: r.get(k) for k in keep if r.get(k) is not None}
        if r.get("created_at") is not None:
            item["created_at"] = str(r["created_at"])
        out.append(item)

    online = sum(1 for r in rows if str(r.get("connectivity_status")) == "online")
    provisioned = sum(1 for r in rows if r.get("sensor_active") not in (0, b"\x00", False))
    freshest = min(
        (r.get("minutes_since_last_reading") for r in rows
         if r.get("minutes_since_last_reading") is not None),
        default=None,
    )
    return {
        "sensor_count": len(out),
        "provisioned_count": provisioned,
        "online_count": online,
        "offline_count": len(out) - online,
        "newest_reading_minutes_ago": freshest,
        "note": (
            "'provisioned' = sensor_master.active (installed on the books). "
            "'online' = a reading arrived inside that sensor's offline window. "
            "A sensor can be provisioned and offline; that is what a fault looks like."
        ),
        "sensors": out,
    }
