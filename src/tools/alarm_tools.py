"""Alarm state from ``active_alarm`` / ``historical_alarm``.

These two tables are the TMS backend's own alarm engine and are what the operator
sees on the dashboard, so they are the single source of truth for "is this toilet
in warning/critical". Until now nothing in this package read them: they appeared
only in ``schema.ID_TABLES``, reachable solely if the model spontaneously wrote
SQL. That is why the assistant could say "no sensors are in a warning state"
(computed from live readings against the critical band) and, two turns later,
list three toilets in Warning (read off ``active_alarm``).

Two things about these tables drive the design:

* ``active_alarm`` has ``UNIQUE KEY (toilet_id)`` - it is CURRENT STATE, at most
  one row per toilet, upserted in place. It is not an event log, so its row count
  is "toilets currently in alarm", never "alarms raised".
* ``historical_alarm.cleared_at`` is ``NOT NULL`` - it holds only alarms that
  have been cleared. Any "last N days" answer must UNION it with the still-open
  rows from ``active_alarm`` or it silently undercounts.

Scoping deliberately does NOT reuse the ``company_id`` rule from
``schema.ID_TABLES``. ``UserScope.company_ids`` is derived from the user's
sensors' company, so filtering on it hands an area-granted user every toilet in
the tenant. These tools resolve toilets from the raw grants instead.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

from db import run_query
from logging_setup import get_logger

_LOG = get_logger("alarm_tools")

# Worst first; anything unrecognised sorts last but is never dropped.
SEVERITY_ORDER = ("CRITICAL", "WARNING", "INFO")


# --------------------------------------------------------------------------- #
# Message rendering
# --------------------------------------------------------------------------- #
# active_alarm.message is written by the external TMS backend and pairs a band
# verdict with a descriptive label produced by a different scale, which can
# contradict each other outright:
#     "CH4: 4.0ppm (Warning) - Normal (CH4)"
#     "CO2: 418.1 ppm (Warning) - Fresh air (CO2)"
# 418 ppm CO2 is ordinary outdoor air. Echoing that verbatim to an operator is
# worse than useless, so the trailing label is dropped and the reading is
# restated against the threshold that actually fired. The original is always
# kept under `raw_message`.
_MEASURE_RE = re.compile(
    r"(?P<gas>NH3|H2S|CO2|CH4|WATER|TEMP|HUMIDITY)\s*:\s*"
    r"(?P<value>-?\d+(?:\.\d+)?)\s*(?P<unit>ppm|%|°?C)?\s*"
    r"(?:\(\s*(?P<band>critical|warning|info|ok|normal)\s*\))?",
    re.IGNORECASE,
)
# " - Normal (CH4)", " - Fresh air (CO2)", " - Dirty toilet (H2S)": a descriptive
# tail keyed by gas name.
_TRAILING_LABEL_RE = re.compile(
    r"\s*[-–]\s*(?P<label>[A-Za-z][A-Za-z /]*?)\s*"
    r"\(\s*(?:NH3|H2S|CO2|CH4|WATER|TEMP|HUMIDITY)\s*\)",
    re.IGNORECASE,
)

# Only a tail that asserts everything is FINE contradicts a warning/critical row.
# "Dirty toilet" or "Foul odour" agrees with the severity and is genuinely useful
# to an operator, so it is kept - stripping every tail alike threw away the half
# of the message that was worth reading.
_BENIGN_LABELS = frozenset({
    "normal", "fresh air", "good", "ok", "okay", "clean", "safe", "acceptable",
    "healthy", "fine", "no risk", "low",
})

_UNIT_FOR = {"NH3": "ppm", "H2S": "ppm", "CO2": "ppm", "CH4": "ppm", "WATER": "%"}


def _fmt(value: float, gas: str) -> str:
    """CO2 reads as whole ppm; everything else keeps one decimal."""
    return f"{value:.0f}" if gas.upper() == "CO2" else f"{value:.1f}"


def _strip_contradictory_labels(text: str, severity: str) -> tuple[str, List[str]]:
    """Remove only the descriptive tails that contradict the row's severity.

    Returns ``(cleaned_text, kept_labels)``. On an INFO/OK row nothing
    contradicts, so every label survives.
    """
    sev = (severity or "").strip().lower()
    alarming = sev in ("warning", "critical", "major", "minor", "alarm")
    kept: List[str] = []

    def _sub(match: "re.Match[str]") -> str:
        label = (match.group("label") or "").strip()
        if alarming and label.lower() in _BENIGN_LABELS:
            return ""  # "(Warning) - Normal" says two opposite things at once
        if label:
            kept.append(label)
        return ""

    return _TRAILING_LABEL_RE.sub(_sub, text).strip(" -–;,"), kept


def render_alarm_message(message: Any, severity: Any = "") -> str:
    """Re-render a stored alarm message for display.

    Drops only the descriptive tail that CONTRADICTS the row's severity, keeps an
    informative one, and normalises spacing and units. If the message does not
    match the expected shape it is returned trimmed but otherwise untouched -
    never invent structure that is not there.
    """
    text = str(message or "").strip()
    if not text:
        return ""

    cleaned, kept_labels = _strip_contradictory_labels(text, str(severity or ""))
    parts: List[str] = []
    for m in _MEASURE_RE.finditer(cleaned):
        gas = m.group("gas").upper()
        try:
            value = float(m.group("value"))
        except (TypeError, ValueError):
            continue
        unit = m.group("unit") or _UNIT_FOR.get(gas, "")
        band = (m.group("band") or str(severity) or "").strip().lower()
        # "normal"/"ok" inside a row whose severity is Warning is the very
        # contradiction being removed; fall back to the row's own severity.
        if band in ("normal", "ok", ""):
            band = str(severity or "").strip().lower()
        label = f" ({band})" if band else ""
        parts.append(f"{gas} {_fmt(value, gas)} {unit}".rstrip() + label)

    if not parts:
        return cleaned
    rendered = "; ".join(parts)
    if kept_labels:
        rendered += " - " + ", ".join(dict.fromkeys(kept_labels))
    return rendered


def describe_alarm_threshold(gas: Any, warning: Any = None, critical: Any = None) -> str:
    """"warning limit 25, critical 50" - context for why an alarm fired."""
    bits = []
    for name, val in (("warning limit", warning), ("critical", critical)):
        if val is None:
            continue
        try:
            bits.append(f"{name} {float(val):g}")
        except (TypeError, ValueError):
            continue
    return ", ".join(bits)


# --------------------------------------------------------------------------- #
# Scoping
# --------------------------------------------------------------------------- #
def _alarm_scope_clause(scope: Any, alias: str = "aa") -> tuple[str, tuple]:
    """Restrict alarms to toilets the user was actually granted.

    Mirrors ``scope._expand_windows`` by resolving from the RAW grants, so a
    company grant still covers a toilet that has no sensor installed yet, while
    an area grant does not leak the rest of the tenant.
    """
    if scope is None or getattr(scope, "unrestricted", False):
        return "", ()

    grants = getattr(scope, "grants", None) or {}
    clauses: List[str] = []
    params: List[Any] = []
    for key, column in (("company", "ol2.company_id"), ("location", "ol2.id"),
                        ("area", "a2.id"), ("toilet", "t2.id")):
        ids = sorted(grants.get(key) or ())
        if ids:
            clauses.append(f"{column} IN ({', '.join(['%s'] * len(ids))})")
            params.extend(ids)

    if not clauses:
        # Fail closed. An empty grant set must never mean "no filter".
        return " AND 1=0 ", ()

    sql = (
        f" AND {alias}.toilet_id IN ("
        " SELECT t2.id FROM toilets t2"
        " LEFT JOIN areas a2 ON a2.id = t2.area_id"
        " LEFT JOIN org_locations ol2 ON ol2.id = a2.location_id"
        f" WHERE ({' OR '.join(clauses)}) ) "
    )
    return sql, tuple(params)


def _place_clause(place: Optional[Dict[str, Any]], alias: str = "aa") -> tuple[str, tuple]:
    """Narrow to a place the user named, via the same toilet subquery."""
    if not place or not place.get("matched"):
        return "", ()
    clauses: List[str] = []
    params: List[Any] = []
    for key, column in (("company_ids", "ol3.company_id"), ("location_ids", "ol3.id"),
                        ("area_ids", "a3.id"), ("toilet_ids", "t3.id")):
        ids = sorted(place.get(key) or ())
        if ids:
            clauses.append(f"{column} IN ({', '.join(['%s'] * len(ids))})")
            params.extend(ids)
    if not clauses:
        return "", ()
    sql = (
        f" AND {alias}.toilet_id IN ("
        " SELECT t3.id FROM toilets t3"
        " LEFT JOIN areas a3 ON a3.id = t3.area_id"
        " LEFT JOIN org_locations ol3 ON ol3.id = a3.location_id"
        f" WHERE ({' OR '.join(clauses)}) ) "
    )
    return sql, tuple(params)


def _severity_clause(severity: str, alias: str = "aa") -> tuple[str, tuple]:
    sev = (severity or "").strip()
    if not sev:
        return "", ()
    return f" AND UPPER({alias}.severity) = UPPER(%s) ", (sev,)


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #
_ACTIVE_SELECT = """
SELECT aa.id, aa.toilet_id, aa.toilet_name, aa.zone, aa.location AS alarm_location,
       aa.device_id, aa.alarm_type, aa.severity, aa.status, aa.message,
       aa.triggered_at, aa.last_seen_at, aa.acknowledged_at, aa.acknowledged_by,
       aa.assigned_to,
       TIMESTAMPDIFF(MINUTE, aa.triggered_at, NOW()) AS open_for_minutes,
       t.name AS toilet_name_db, ar.name AS area_name, ol.name AS site_name
FROM active_alarm aa
LEFT JOIN toilets t        ON t.id  = aa.toilet_id
LEFT JOIN areas ar         ON ar.id = t.area_id
LEFT JOIN org_locations ol ON ol.id = ar.location_id
WHERE 1=1
"""


def get_active_alarms(
    scope: Any = None,
    place: Optional[Dict[str, Any]] = None,
    severity: str = "",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    scope_sql, scope_params = _alarm_scope_clause(scope)
    place_sql, place_params = _place_clause(place)
    sev_sql, sev_params = _severity_clause(severity)
    sql = _ACTIVE_SELECT + scope_sql + place_sql + sev_sql + """
    ORDER BY FIELD(UPPER(aa.severity), 'CRITICAL', 'WARNING', 'INFO'),
             aa.triggered_at DESC
    LIMIT %s
    """
    params = (*scope_params, *place_params, *sev_params, max(1, int(limit)))
    return run_query(sql, params)


def get_alarm_history(
    scope: Any = None,
    days_back: int = 14,
    place: Optional[Dict[str, Any]] = None,
    severity: str = "",
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Cleared alarms in the window PLUS anything still open that started in it.

    The UNION is not optional: ``historical_alarm`` only ever holds cleared rows,
    so on its own it reports zero for an incident that is still ongoing.
    """
    days = max(1, min(int(days_back), 3650))
    h_scope, h_scope_p = _alarm_scope_clause(scope, "ha")
    h_place, h_place_p = _place_clause(place, "ha")
    h_sev, h_sev_p = _severity_clause(severity, "ha")
    a_scope, a_scope_p = _alarm_scope_clause(scope, "aa")
    a_place, a_place_p = _place_clause(place, "aa")
    a_sev, a_sev_p = _severity_clause(severity, "aa")

    sql = f"""
    SELECT * FROM (
        SELECT 'cleared' AS state, ha.toilet_id, ha.toilet_name, ha.zone,
               ha.device_id, ha.alarm_type, ha.severity, ha.message,
               ha.triggered_at, ha.cleared_at, ha.clear_reason,
               TIMESTAMPDIFF(MINUTE, ha.triggered_at, ha.cleared_at) AS duration_minutes
        FROM historical_alarm ha
        WHERE ha.triggered_at >= (NOW() - INTERVAL %s DAY)
        {h_scope} {h_place} {h_sev}
        UNION ALL
        SELECT 'open' AS state, aa.toilet_id, aa.toilet_name, aa.zone,
               aa.device_id, aa.alarm_type, aa.severity, aa.message,
               aa.triggered_at, NULL AS cleared_at, NULL AS clear_reason,
               TIMESTAMPDIFF(MINUTE, aa.triggered_at, NOW()) AS duration_minutes
        FROM active_alarm aa
        WHERE aa.triggered_at >= (NOW() - INTERVAL %s DAY)
        {a_scope} {a_place} {a_sev}
    ) u
    ORDER BY u.triggered_at DESC
    LIMIT %s
    """
    params = (days, *h_scope_p, *h_place_p, *h_sev_p,
              days, *a_scope_p, *a_place_p, *a_sev_p,
              max(1, int(limit)))
    return run_query(sql, params)


# --------------------------------------------------------------------------- #
# Payload shaping
# --------------------------------------------------------------------------- #
def _name_of(row: Dict[str, Any]) -> str:
    """Prefer the live toilet name; fall back to the alarm's stored copy.

    Never falls back to the MAC: presenting a device id as the headline is what
    made answers read like a database dump.
    """
    for key in ("toilet_name_db", "toilet_name"):
        val = (row.get(key) or "").strip() if isinstance(row.get(key), str) else row.get(key)
        if val:
            return str(val)
    return f"toilet {row.get('toilet_id')}" if row.get("toilet_id") else "unknown toilet"


def _count_by(rows: Sequence[Dict[str, Any]], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        val = r.get(key)
        label = str(val).upper() if key == "severity" else str(val or "unknown")
        out[label] = out.get(label, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def summarize_active_alarms(
    rows: Sequence[Dict[str, Any]],
    scope_block: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    alerts = []
    for r in rows:
        alerts.append({
            "toilet": _name_of(r),
            "site": r.get("site_name") or r.get("alarm_location"),
            "zone": r.get("area_name") or r.get("zone"),
            "alarm_type": r.get("alarm_type"),
            "severity": str(r.get("severity") or "").upper(),
            "message": render_alarm_message(r.get("message"), r.get("severity")),
            "raw_message": r.get("message"),
            "triggered_at": str(r.get("triggered_at")) if r.get("triggered_at") else None,
            "open_for_minutes": r.get("open_for_minutes"),
            "acknowledged": r.get("acknowledged_at") is not None,
            "status": r.get("status"),
        })
    return {
        "scope": scope_block or {},
        "alert_count": len(alerts),
        "by_severity": _count_by(rows, "severity"),
        "by_type": _count_by(rows, "alarm_type"),
        "unacknowledged_count": sum(1 for a in alerts if not a["acknowledged"]),
        "alerts": alerts,
        "note": (
            "active_alarm is CURRENT STATE: at most one row per toilet, no history. "
            "alert_count is how many toilets are in alarm right now, NOT how many "
            "alarms were raised. An empty list is a real answer - it means nothing "
            "is in alarm - say that plainly, but say ONLY that. This tool carries "
            "no live readings, so an empty list is not evidence that levels are "
            "normal, that sensors are online, or that nothing needs attention: "
            "sensors can sit at critical gas severity with no open alarm row. "
            "Never round an empty alert list up to 'all sensors are reporting "
            "normal levels' - call latest_sensor_status if the user asked about "
            "state rather than alarms. For a date range use alert_history. "
            "'message' has been re-rendered from the stored text; 'raw_message' is "
            "the original."
        ),
    }


def summarize_alarm_history(
    rows: Sequence[Dict[str, Any]],
    days_back: int,
    scope_block: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    alerts = []
    durations: List[int] = []
    for r in rows:
        cleared = r.get("cleared_at")
        alerts.append({
            "toilet": _name_of(r),
            "zone": r.get("zone"),
            "alarm_type": r.get("alarm_type"),
            "severity": str(r.get("severity") or "").upper(),
            "message": render_alarm_message(r.get("message"), r.get("severity")),
            "raw_message": r.get("message"),
            "state": r.get("state"),
            "triggered_at": str(r.get("triggered_at")) if r.get("triggered_at") else None,
            "cleared_at": str(cleared) if cleared else None,
            "clear_reason": r.get("clear_reason"),
            "duration_minutes": r.get("duration_minutes"),
        })
        if r.get("state") == "cleared" and isinstance(r.get("duration_minutes"), int):
            durations.append(r["duration_minutes"])

    open_now = sum(1 for a in alerts if a["state"] == "open")
    return {
        "scope": scope_block or {},
        "window": {"days_back": days_back},
        "alert_count": len(alerts),
        "open_now": open_now,
        "cleared_in_window": len(alerts) - open_now,
        "by_severity": _count_by(rows, "severity"),
        "by_type": _count_by(rows, "alarm_type"),
        "by_toilet": _count_by(
            [{"toilet": _name_of(r)} for r in rows], "toilet"
        ),
        "mean_time_to_clear_minutes": (
            round(sum(durations) / len(durations)) if durations else None
        ),
        "alerts": alerts,
        "note": (
            "Alarms raised in the last {d} day(s): cleared ones from "
            "historical_alarm plus any still open. This is the correct source for "
            "any 'last N days/weeks' alert question - sensor_master installation "
            "dates are NOT alarms. 'message' has been re-rendered; 'raw_message' "
            "is the original."
        ).format(d=days_back),
    }
