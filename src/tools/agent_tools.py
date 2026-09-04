"""RBAC-scoped, read-only tools exposed to the LLM agent.

``build_tools(user_id, user_role)`` returns a per-request list of LangChain
tools with the user's resolved scope baked in via closures. Every role gets the
dynamic ``query_database`` tool: :mod:`sql_guard` rewrites the statement so each
table is replaced by a sub-select filtered to that scope, which makes raw SQL
safe for non-admins instead of restricting them to fixed query shapes.
"""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any, Dict, List

from langchain_core.tools import StructuredTool

from config import ADMIN_ROLES, get_settings
from alerts import evaluate_gas_alerts, evaluate_water_alerts
from catalog import (resolve_entity as catalog_resolve_entity,
                     resolve_place as catalog_resolve_place, scope_overview)
from reference import compare as reference_compare, lookup as reference_lookup
from scope import resolve_scope, shared_device_ids
from sql_guard import SqlNotAllowed, guard_sql
from agents.analytics import (
    crowd_routing_suggestions,
    gas_correlation_analysis,
    water_drop_analysis,
)
from agents.reporting import (
    roi_report_markdown,
    sanitation_worker_daily_markdown,
    single_page_tms_report,
    whole_tms_summary_markdown,
    worker_daily_report,
)
from tools.alarm_tools import (
    get_active_alarms,
    get_alarm_history,
    summarize_active_alarms,
    summarize_alarm_history,
)
from tools.db_tools import (
    get_cleaner_daily_report,
    get_cleaner_roster,
    get_data_entry_rate,
    get_data_redundancy_report,
    get_gas_series,
    get_gases_by_date,
    get_gases_within_minutes,
    get_latest_sensor_status,
    get_unresolved_feedback,
    get_user_scoped_device_ids,
    get_water_histories_for_devices,
    get_water_trend,
)
from db import run_query
from tools.sql_tools import describe_schema
from tools.tool_output import (
    cap_json,
    summarize_gases_rows,
    summarize_sensor_status,
    trim_series,
)

__all__ = ["ADMIN_ROLES", "build_tools"]

# Tools close over the scope resolved when they were built, so this cache must
# expire: without a TTL a revoked user kept full access until process restart.
_TOOLS_CACHE: dict[tuple[int, str], tuple[float, List[StructuredTool]]] = {}
def _out(obj: Any) -> str:
    return cap_json(obj)


def _today() -> str:
    """The database's today - see db.db_today for why not the app's."""
    from db import db_today

    return db_today()


def build_tools(user_id: int, user_role: str) -> List[StructuredTool]:
    role_l = str(user_role or "").lower()
    cache_key = (user_id, role_l)
    ttl = get_settings().tms_query_cache_ttl_sec
    cached = _TOOLS_CACHE.get(cache_key)
    if cached is not None and (time.monotonic() - cached[0]) < ttl:
        return cached[1]

    user_scope = resolve_scope(user_id, user_role)
    is_admin = user_scope.unrestricted

    # db_tools receive the resolved UserScope, not a bare device list: a device id
    # alone cannot express which installation (and therefore which tenant) owns a
    # reading, because the same MAC is reused at other sites in other periods.

    settings = get_settings()

    # ----------------------------- curated tools ----------------------------- #
    def _place_scope_block(place_term: str, place: dict | None,
                           shown: int, total: int | None) -> dict:
        """What the answer must say about which sensors these numbers cover."""
        block: dict = {"sensors_here": shown, "sensors_in_your_access": total,
                       "filtered": bool(place and place.get("matched"))}
        if place_term:
            block["place_requested"] = place_term
        if place and place.get("matched"):
            block["place_matched"] = {"kind": place.get("kind"),
                                      "name": place.get("name"),
                                      "score": place.get("score")}
            if place.get("alternatives"):
                block["alternatives"] = place["alternatives"]
        return block

    def _unmatched_place(place_term: str, place: dict) -> str:
        """Refuse rather than silently widening back to the whole tenant."""
        return _out({
            "place_requested": place_term,
            "matched": False,
            "candidates": place.get("candidates") or [],
            "reason": place.get("reason"),
            "instruction": (
                "This name matched nothing in the user's access. Do NOT fall back "
                "to company-wide numbers as if they were for this place. Say the "
                "name was not found, and offer the closest names in candidates."
            ),
        })

    def latest_sensor_status(place: str = "", include_limits: bool = False,
                             limit: int = 0) -> str:
        """One compact row per sensor: identity, provisioned flag,
        connectivity_status (online/offline), minutes since last reading, the
        latest readings, and a computed per-gas `severity`. Also returns
        provisioned_count / online_count / warning_count / critical_count and a
        `scope` block saying how many sensors these counts cover.

        place: the site, area or toilet the user named, in their own words
        ("kumbha office"). Fuzzy-matched against their access. ALWAYS pass it when
        the user names a place - the counts are otherwise for their entire access
        and will not answer the question they asked.

        Do NOT use `limit` to narrow to a place or a subset you care about: it
        truncates by recency and hands you an arbitrary sample. Set
        include_limits=True only when the user asks for the numeric thresholds."""
        place_info = catalog_resolve_place(place, user_scope) if place.strip() else None
        if place_info is not None and not place_info.get("matched"):
            return _unmatched_place(place, place_info)
        row_limit = limit if limit > 0 else settings.tms_latest_status_max
        rows = get_latest_sensor_status(limit=row_limit, scope=user_scope,
                                        place=place_info)
        payload = summarize_sensor_status(rows, include_limits=include_limits)
        total = None if user_scope.unrestricted else len(user_scope.sensor_ids)
        payload["scope"] = _place_scope_block(place, place_info, len(rows), total)
        return _out(payload)

    def current_alerts(place: str = "", severity: str = "", limit: int = 50) -> str:
        """Alarms that are OPEN RIGHT NOW, from the backend's own alarm table.

        USE THIS for "any alerts?", "what is in alarm", "which toilets are in
        warning/critical state", "which need attention", "unacknowledged alarms".
        This is the authoritative answer to "is it in warning" - do not derive it
        by comparing readings to thresholds yourself, and note that a reading
        below the critical limit does not mean there is no open alarm.

        Each alert carries the toilet name, site/zone, alarm_type, severity
        (CRITICAL/WARNING), a cleaned-up message, when it triggered, how long it
        has been open, and whether it has been acknowledged.

        place: the site/area/toilet the user named, in their own words.
        severity: optional "CRITICAL" or "WARNING" filter.

        This table is CURRENT STATE - at most one row per toilet, no history. For
        "alerts in the last two weeks" or any date range, use alert_history."""
        place_info = catalog_resolve_place(place, user_scope) if place.strip() else None
        if place_info is not None and not place_info.get("matched"):
            return _unmatched_place(place, place_info)
        rows = get_active_alarms(scope=user_scope, place=place_info,
                                 severity=severity, limit=limit)
        block = _place_scope_block(place, place_info, len(rows), None)
        return _out(summarize_active_alarms(rows, block))

    def alert_history(days_back: int = 14, place: str = "", severity: str = "",
                      limit: int = 100) -> str:
        """Alarms raised over the last N days: cleared ones plus any still open.

        THIS is the tool for "alerts in the last 2 weeks", "alarms last month",
        "warning history", "how often does this toilet alarm". NEVER answer a
        date-range alert question from sensor_master installation dates, from
        last-updated timestamps, or from gases_data - none of those are alarms.

        Returns per-alarm rows (toilet, type, severity, triggered_at, cleared_at,
        clear_reason, duration_minutes, state=open|cleared) plus counts by
        severity, type and toilet, and the window actually covered."""
        place_info = catalog_resolve_place(place, user_scope) if place.strip() else None
        if place_info is not None and not place_info.get("matched"):
            return _unmatched_place(place, place_info)
        rows = get_alarm_history(scope=user_scope, days_back=days_back,
                                 place=place_info, severity=severity, limit=limit)
        block = _place_scope_block(place, place_info, len(rows), None)
        return _out(summarize_alarm_history(rows, days_back, block))

    def water_trend(device_id: str, points: int = 120) -> str:
        """Water-level history for one device_id."""
        rows = get_water_trend(device_id, points=points, scope=user_scope)
        return _out({"device_id": device_id, **trim_series(rows)})

    def gas_series(device_id: str, points: int = 240) -> str:
        """Gas/footfall/water history for one device_id."""
        rows = get_gas_series(device_id, points=points, scope=user_scope)
        return _out({"device_id": device_id, **trim_series(rows)})

    def gases_by_date(report_date: str) -> str:
        """Per-device gas summary for a date (YYYY-MM-DD): latest + averages."""
        rows = get_gases_by_date(report_date, scope=user_scope)
        return _out(summarize_gases_rows(rows, report_date=report_date))

    def gases_within_minutes(minutes: int) -> str:
        """Per-device summary of sensor readings within the last N minutes
        (e.g. last 6 hours = 360)."""
        rows = get_gases_within_minutes(minutes, scope=user_scope)
        return _out(summarize_gases_rows(rows, window_minutes=minutes))

    def unresolved_feedback(limit: int = 50) -> str:
        """Open (non-resolved) toilet feedback / complaints with rating + comment."""
        return _out(get_unresolved_feedback(limit=limit, scope=user_scope))

    def cleaner_daily_report(report_date: str) -> str:
        """Cleaner/worker check-in log (name, RFID, in/out, minutes) for a date (YYYY-MM-DD)."""
        return _out(get_cleaner_daily_report(report_date, scope=user_scope))

    def list_cleaners() -> str:
        """Cleaner roster with RFID, check-in counts and last_seen. Use for roster
        questions (not date-specific). Includes cleaners with zero check-ins."""
        rows = get_cleaner_roster(scope=user_scope)
        payload = {"cleaner_count": len(rows), "cleaners": rows}
        suspect = sum(int(r.get("suspect_duration_rows") or 0) for r in rows)
        if suspect:
            payload["suspect_duration_rows"] = suspect
            payload["note"] = (
                f"{suspect} cleaner_log row(s) have a negative duration "
                "(out_time before in_time) and are EXCLUDED from total_minutes. "
                "Those totals are therefore understated. Say the affected rows "
                "have bad timestamps rather than reporting a negative or "
                "silently-wrong duration."
            )
        return _out(payload)

    def data_entry_rate() -> str:
        """Per-device data ingestion rate: avg/min/max seconds between readings."""
        return _out(get_data_entry_rate(scope=user_scope))

    def data_redundancy_report() -> str:
        """Duplicate / redundant row counts across the main tables."""
        return _out(get_data_redundancy_report(scope=user_scope))

    # --------------------------- analytics tools ---------------------------- #
    def crowd_routing(top_k: int = 5) -> str:
        """Suggest least-busy toilets (lowest current footfall) for crowd routing."""
        latest = get_latest_sensor_status(limit=settings.tms_latest_status_max, scope=user_scope)
        return _out(crowd_routing_suggestions(latest, top_k))

    def water_drop(device_id: str = "") -> str:
        """Water trend + rapid-drop analysis for a device."""
        if not device_id:
            latest = get_latest_sensor_status(limit=1, scope=user_scope)
            device_id = latest[0]["device_id"] if latest else ""
        if not device_id:
            return _out({"error": "no device available in scope"})
        series = get_water_trend(device_id, points=120, scope=user_scope)
        result = water_drop_analysis(series, rapid_drop_threshold=settings.tms_water_rapid_drop)
        return _out({"device_id": device_id, **result})

    def gas_correlation(device_id: str = "") -> str:
        """Correlations among gases/footfall/water for a device."""
        if not device_id:
            latest = get_latest_sensor_status(limit=1, scope=user_scope)
            device_id = latest[0]["device_id"] if latest else ""
        if not device_id:
            return _out({"error": "no device available in scope"})
        series = get_gas_series(device_id, points=240, scope=user_scope)
        return _out({"device_id": device_id, **gas_correlation_analysis(series)})

    # ---------------------------- report tools ------------------------------ #
    def executive_summary() -> str:
        """Whole-site executive summary markdown: KPIs, per-toilet status, water
        and gas alerts, and crowd routing."""
        latest = get_latest_sensor_status(limit=settings.tms_latest_status_max, scope=user_scope)
        feedback = get_unresolved_feedback(limit=50, scope=user_scope)
        device_ids = [
            str(r["device_id"]) for r in latest if r.get("device_id")
        ][: settings.tms_max_devices_water_history]
        histories: Dict[str, List[Dict[str, Any]]] = {}
        if device_ids:
            histories = get_water_histories_for_devices(
                device_ids,
                points_per=settings.tms_water_history_points,
                scope=user_scope,
            )
        _wrows, water_chat = evaluate_water_alerts(latest, histories, settings)
        _grows, gas_chat = evaluate_gas_alerts(latest, settings)
        crowd_lines = [
            f"Prefer {c.get('device_id')} ({c.get('name') or 'unnamed'}) - "
            f"footfall {c.get('person_count')}, loc {c.get('location') or '-'}"
            for c in crowd_routing_suggestions(latest, 5)
        ]
        md = whole_tms_summary_markdown(
            latest, feedback, water_chat, gas_chat, crowd_lines, None
        )
        return cap_json({"markdown": md})

    def roi_report() -> str:
        """ROI / value report markdown driven by live KPIs."""
        latest = get_latest_sensor_status(limit=settings.tms_latest_status_max, scope=user_scope)
        feedback = get_unresolved_feedback(limit=50, scope=user_scope)
        sp = single_page_tms_report(latest, feedback) if latest else {"kpis": {}}
        return cap_json({"markdown": roi_report_markdown(sp.get("kpis"))})

    def worker_daily(report_date: str = "") -> str:
        """Sanitation worker daily report markdown for a date (defaults to today)."""
        report_date = report_date or _today()
        entries = get_cleaner_daily_report(report_date, scope=user_scope)
        md = sanitation_worker_daily_markdown(report_date, worker_daily_report(entries))
        return cap_json({"markdown": md})

    # ---------------------------- reference data ---------------------------- #
    def gas_reference(gas: str = "") -> str:
        """Published exposure standards and health effects for NH3, H2S, CO2, CH4.
        Use for ANY question about WHO/OSHA/NIOSH/ACGIH limits, safe or normal
        levels, health effects, or whether a reading is concerning. Every figure
        carries its issuing body, averaging time and limit type. Never quote a
        standard from memory - if it is not here, say so."""
        return _out(reference_lookup(gas))

    def compare_to_standards(gas: str, reading_ppm: float) -> str:
        """Place a measured ppm reading against each published limit for that gas,
        labelling which body set it and what kind of limit it is (odour threshold
        vs health guideline vs occupational limit). Use this instead of judging a
        reading against a remembered number."""
        return _out(reference_compare(gas, reading_ppm))

    # ------------------------ resolution / discovery ------------------------ #
    def resolve_name(term: str, kinds: str = "") -> str:
        """Look up a place/toilet/sensor/device name the user mentioned and get
        its real ids. Pass their exact words (incl. MAC addresses). Leave kinds
        empty unless certain. Empty matches = genuinely not in scope.

        THIS IS A LOOKUP STEP, NOT AN ANSWER. The moment it returns, continue and
        answer the question that was pending, passing what it found to the data
        tools. Replying with what resolve_name found - "there is a location named
        X under Y" - and stopping is a failed turn. The ids it returns
        (company_id, location_id, area_id, toilet_id, sensor_id) are for tool
        arguments only: never show an id or a company name to the user.

        To filter data BY a place, you usually do not need this at all - pass the
        user's words straight to the `place` argument of latest_sensor_status,
        current_alerts or alert_history."""
        kind_list = [k.strip() for k in kinds.split(",") if k.strip()] or None
        return _out(catalog_resolve_entity(term, user_scope, kinds=kind_list))

    def my_access() -> str:
        """What this user may see: companies, locations, areas, toilets, sensors."""
        return _out(scope_overview(user_scope))

    # ---------------------------- schema / sql ------------------------------ #
    def schema_overview() -> str:
        """Live database schema (tables and columns). Call this before writing SQL."""
        return describe_schema()

    def query_database(sql: str) -> str:
        """Read-only SQL SELECT for anything the curated tools miss. Plain MySQL;
        the access filter is injected automatically - do not add permission
        conditions. Single SELECT/WITH, row-capped."""
        try:
            safe_sql = guard_sql(sql, user_scope)
        except SqlNotAllowed as exc:
            return _out({
                "status": "QUERY_REJECTED",
                "error": str(exc),
                "sql_rejected": sql,
                "instruction": (
                    "The statement was rejected before running, so no data was "
                    "retrieved. This is not an empty result - rephrase the query."
                ),
            })
        try:
            rows = run_query(safe_sql)
        except Exception as exc:
            # A failed query is NOT an empty result. Without this the model read
            # "Unknown column" as "there are no sensors" and told the user so.
            hint = ""
            text = str(exc)
            if "Unknown column" in text:
                hint = (
                    " The column does not exist. Call schema_overview and use the "
                    "FOREIGN KEYS section for the correct join path - sensor_master "
                    "has no company_id or location_id; reach the company via "
                    "toilet -> area -> org_locations -> companies."
                )
            return _out({
                "status": "QUERY_FAILED",
                "error": f"SQL execution failed: {exc}",
                "sql": safe_sql,
                "instruction": (
                    "This statement did not run, so NO data was retrieved. This is a "
                    "query error, NOT an empty result - do not tell the user there is "
                    "no data. Correct the SQL and try again, or use a curated tool."
                    + hint
                ),
            })
        cap = settings.tms_sql_row_cap
        payload: Dict[str, Any] = {
            "sql_executed": safe_sql,
            "row_count": len(rows),
            "rows": rows[:cap],
        }
        if len(rows) > cap:
            payload["truncated"] = True
            payload["note"] = (
                f"Showing first {cap} of {len(rows)} rows; use GROUP BY or aggregates."
            )
        return _out(payload)

    tools: List[StructuredTool] = [
        StructuredTool.from_function(gas_reference),
        StructuredTool.from_function(compare_to_standards),
        StructuredTool.from_function(resolve_name),
        StructuredTool.from_function(my_access),
        StructuredTool.from_function(latest_sensor_status),
        StructuredTool.from_function(current_alerts),
        StructuredTool.from_function(alert_history),
        StructuredTool.from_function(water_trend),
        StructuredTool.from_function(gas_series),
        StructuredTool.from_function(gases_by_date),
        StructuredTool.from_function(gases_within_minutes),
        StructuredTool.from_function(unresolved_feedback),
        StructuredTool.from_function(cleaner_daily_report),
        StructuredTool.from_function(list_cleaners),
        StructuredTool.from_function(data_entry_rate),
        StructuredTool.from_function(data_redundancy_report),
        StructuredTool.from_function(crowd_routing),
        StructuredTool.from_function(water_drop),
        StructuredTool.from_function(gas_correlation),
        StructuredTool.from_function(executive_summary),
        StructuredTool.from_function(roi_report),
        StructuredTool.from_function(worker_daily),
        StructuredTool.from_function(schema_overview),
    ]

    # Dynamic SQL is safe for every role: guard_sql rewrites the AST so each table
    # is replaced by a sub-select filtered to this user's scope.
    if is_admin or settings.tms_dynamic_sql_for_all:
        tools.append(StructuredTool.from_function(query_database))

    _TOOLS_CACHE[cache_key] = (time.monotonic(), tools)
    return tools
