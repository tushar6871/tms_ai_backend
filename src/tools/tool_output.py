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


def _largest_list_key(obj: Dict[str, Any]) -> Optional[str]:
    """The key holding the bulk of the payload, if it is a list of rows."""
    best, best_size = None, 0
    for key, value in obj.items():
        if isinstance(value, list) and len(value) > 1:
            size = len(json.dumps(value, default=str, ensure_ascii=False))
            if size > best_size:
                best, best_size = key, size
    return best


def _trim_rows(obj: Dict[str, Any], limit: int) -> Optional[str]:
    """Drop whole rows until the payload fits, keeping the JSON valid.

    Slicing the serialized text instead - which is what this used to do - hands
    the model a fragment cut off mid-row. It cannot parse it, so it reports
    whatever rows survived and guesses at the rest, and asking for "all of
    them" makes it call the tool again and again until the graph hits its
    recursion limit. Dropping rows keeps the structure intact and states the
    count exactly, so the model can tell the user the truth in one turn.
    """
    key = _largest_list_key(obj)
    if key is None:
        return None
    rows = obj[key]
    total = len(rows)
    keep = total
    while keep > 0:
        candidate = dict(obj)
        candidate[key] = rows[:keep]
        candidate["rows_total"] = total
        candidate["rows_shown"] = keep
        candidate["rows_omitted"] = total - keep
        if keep < total:
            # Append, never replace. Several payloads carry a note of their own,
            # and the one on a SQL result already says how many rows the database
            # actually held ("Showing first 100 of 500"). Overwriting it left the
            # model able to report 100 as the total when the true answer was 500,
            # and deleted the severity/connectivity semantics note on a large
            # fleet - exactly when the payload is big enough to need it.
            size_note = (
                f"{total - keep} of the {total} {key} IN THIS RESULT were then "
                f"dropped to stay within the token limit; the {keep} shown are "
                "complete and accurate. Calling this tool again returns the same "
                "rows - to see the rest, ask for a narrower slice (one site or "
                "device) or use query_database with a filter. Tell the user "
                "exactly how many were omitted, and do not present rows_total as "
                "the number of matching records if a count field above says "
                "otherwise."
            )
            existing = str(candidate.get("note") or "").strip()
            candidate["note"] = f"{existing} {size_note}".strip() if existing else size_note
        text = json.dumps(candidate, default=str, ensure_ascii=False)
        if len(text) <= limit:
            return text
        keep = keep - 1 if keep <= 4 else int(keep * 0.8)
    return None


def cap_json(obj: Any, max_chars: Optional[int] = None) -> str:
    """Serialize to JSON, shedding whole rows if it is too large for the LLM."""
    limit = max_chars if max_chars is not None else get_settings().tms_tool_output_max_chars
    text = json.dumps(obj, default=str, ensure_ascii=False)
    if len(text) <= limit:
        return text
    if isinstance(obj, dict):
        trimmed = _trim_rows(obj, limit)
        if trimmed is not None:
            return trimmed
    # Nothing row-shaped to shed: say so plainly rather than shipping a
    # fragment that looks like data.
    return json.dumps(
        {
            "truncated": True,
            "original_chars": len(text),
            "preview": text[: max(500, limit // 2)],
            "note": "Output was truncated to stay within token limits and the "
            "preview below is an incomplete fragment - do not read values out of "
            "it. Use a narrower query, one device, or aggregated SQL.",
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
# Order matters: this is the key order the model reads, and it used to put the
# MAC second, which taught it to headline device ids. The human-readable names
# come first now.
#
# `site_name`/`area_name`/`toilet_name` are the real org tree (org_locations ->
# areas -> toilets). `location`/`zone`/`ward` are free-text sensor_master columns
# that mean whatever was typed into them - kept, but they are not the hierarchy.
_STATUS_CORE = (
    "sensor_id", "name", "toilet_name", "area_name", "site_name",
    "device_id", "location", "zone", "ward",
    "sensor_active", "connectivity_status", "minutes_since_last_reading",
    "created_at",
)
_STATUS_READINGS = ("nh3", "h2s", "co2", "ch4", "water_tank_pct", "person_count")
_STATUS_LIMITS = ("effective_nh3_max", "effective_h2s_max",
                  "effective_co2_max", "effective_ch4_max",
                  "effective_nh3_warning", "effective_h2s_warning",
                  "effective_co2_warning", "effective_ch4_warning",
                  "effective_water_low", "effective_water_critical")


def summarize_sensor_status(
    rows: List[Dict[str, Any]],
    *,
    include_limits: bool = False,
) -> Dict[str, Any]:
    """Compact one row per sensor: who it is, whether it is reporting, latest values.

    Each sensor also carries a precomputed ``severity`` verdict. That is
    deliberate and unconditional: asking the model to compare readings against
    thresholds itself is what produced inconsistent "is it in warning" answers,
    and it is arithmetic the grounding check cannot verify (it only checks that
    numbers appear in the evidence, not that a comparison was done correctly).
    """
    from thresholds import classify_gas_severity, warning_bands_configured

    settings = get_settings()
    keep = list(_STATUS_CORE) + list(_STATUS_READINGS)
    if include_limits:
        keep += list(_STATUS_LIMITS)

    out: List[Dict[str, Any]] = []
    worst_levels: List[str] = []
    for r in rows:
        item = {k: r.get(k) for k in keep if r.get(k) is not None}
        if r.get("created_at") is not None:
            item["created_at"] = str(r["created_at"])
        severity = classify_gas_severity(r, settings)
        # Added after the comprehension above, which drops None values: a sensor
        # with no reading still needs a severity ("unknown"), not a missing key.
        item["severity"] = severity
        worst_levels.append(severity["worst"])
        out.append(item)

    online = sum(1 for r in rows if str(r.get("connectivity_status")) == "online")
    provisioned = sum(1 for r in rows if r.get("sensor_active") not in (0, b"\x00", False))
    freshest = min(
        (r.get("minutes_since_last_reading") for r in rows
         if r.get("minutes_since_last_reading") is not None),
        default=None,
    )
    # A sensor whose worst gas is critical can still have OTHER gases sitting at
    # warning level, and worst-only counting hides them: asked "which toilets are
    # in warning?", the assistant answered "none" while Z2 T1 had H2S and CO2 in
    # warning and TOILET 1 had NH3, each masked by a critical on another gas.
    warning_gas_sensors = [
        (o.get("toilet_name") or o.get("name") or o.get("device_id"))
        for o in out
        if any(level == "warning"
               for gas, level in (o.get("severity") or {}).items() if gas != "worst")
    ]

    return {
        "sensor_count": len(out),
        "provisioned_count": provisioned,
        "online_count": online,
        "offline_count": len(out) - online,
        "warning_count": sum(1 for lv in worst_levels if lv == "warning"),
        "sensors_with_a_gas_in_warning": warning_gas_sensors,
        "gas_in_warning_count": len(warning_gas_sensors),
        "critical_count": sum(1 for lv in worst_levels if lv == "critical"),
        "warning_bands_configured": warning_bands_configured(rows, settings),
        "newest_reading_minutes_ago": freshest,
        "note": (
            "'provisioned' = sensor_master.active (installed on the books). "
            "'online' = a reading arrived inside that sensor's offline window. "
            "A sensor can be provisioned and offline; that is what a fault looks like. "
            "'severity' is computed from this sensor's own warning/critical "
            "thresholds - use it, do not re-compare the numbers. A gas listed false "
            "in warning_bands_configured has no warning level set anywhere, so only "
            "its critical band is meaningful for that gas. 'warning_count' counts "
            "sensors whose WORST gas is warning; a sensor whose worst is critical "
            "can still have other gases at warning level, and those sensors are "
            "named in sensors_with_a_gas_in_warning. So when asked which toilets "
            "are 'in warning' and warning_count is 0, never answer a bare 'none': "
            "say no sensor's overall state is warning, then name the sensors that "
            "do have a gas at warning level and which gas it is. These counts "
            "cover the sensors in THIS result only - say so when you quote them."
        ),
        "sensors": out,
    }
