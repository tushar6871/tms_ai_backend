from __future__ import annotations

from typing import Any, Dict, List, Optional

from config import get_settings
from db import run_query
from db_schema import has_device_latest_reading_table
from query_cache import cache_get_or_set
from schema import SENSOR_THRESHOLD_JOIN
from scope import UserScope

_WATER_TANK_PCT = """
           CASE
             WHEN sm.tank_height_cm IS NOT NULL AND sm.tank_height_cm > 0 AND gd.water IS NOT NULL
             THEN ROUND(((sm.tank_height_cm - gd.water) / sm.tank_height_cm) * 100, 2)
             ELSE NULL
           END AS water_tank_pct"""

_WATER_TANK_PCT_DLR = """
           CASE
             WHEN sm.tank_height_cm IS NOT NULL AND sm.tank_height_cm > 0 AND dlr.water IS NOT NULL
             THEN ROUND(((sm.tank_height_cm - dlr.water) / sm.tank_height_cm) * 100, 2)
             ELSE NULL
           END AS water_tank_pct"""


def get_user_scoped_device_ids(user_id: int, user_role: str = "") -> List[str]:
    """Device ids visible to a user, resolved from the full org hierarchy.

    Delegates to :mod:`scope`, which walks company -> location -> area -> toilet
    -> sensor across both the modern ``user_scope_assignment`` table and the
    legacy per-entity tables. The old implementation read only
    ``user_sensor_assignment`` and so returned an empty list (which callers then
    treated as "no filter") for every company-level user.
    """
    from scope import resolve_scope

    return resolve_scope(user_id, user_role).device_ids


def _sensor_scope_clause(scope: "UserScope | None", alias: str = "sm") -> tuple[str, tuple[Any, ...]]:
    """Restrict the sensor dimension by primary key.

    ``device_id`` is NOT unique - the same MAC is reinstalled at other sites - so
    filtering sensor_master on device_id matches other tenants' rows. The sensor
    id is unique and already resolved per user, so use that.
    """
    if scope is None or scope.unrestricted:
        return "", ()
    ids = sorted(scope.sensor_ids)
    if not ids:
        return " AND 1=0 ", ()
    placeholders = ", ".join(["%s"] * len(ids))
    return f" AND {alias}.id IN ({placeholders}) ", tuple(ids)


def _fact_scope_clause(
    scope: "UserScope | None",
    device_col: str = "device_id",
    time_col: str | None = "created_at",
) -> tuple[str, tuple[Any, ...]]:
    """Restrict a fact table to (device, install-window) pairs owned by the user.

    Fact rows carry only a device_id, so ownership is decided by which sensor
    installation was live when the row was written.
    """
    if scope is None or scope.unrestricted:
        return "", ()
    if not scope.windows:
        return " AND 1=0 ", ()
    parts: List[str] = []
    params: List[Any] = []
    for w in scope.windows:
        conds = [f"{device_col} = %s"]
        params.append(w.device_id)
        if time_col and w.installed_at is not None:
            conds.append(f"{time_col} >= %s")
            params.append(w.installed_at)
        if time_col and w.uninstalled_at is not None:
            conds.append(f"{time_col} < %s")
            params.append(w.uninstalled_at)
        parts.append("(" + " AND ".join(conds) + ")")
    return " AND (" + " OR ".join(parts) + ") ", tuple(params)


# Per-sensor offline window: sensor override -> app_settings -> env default.
_OFFLINE_THRESHOLD_EXPR = "COALESCE(sm.offline_threshold_minutes, aps.offline_threshold_minutes, %s)"

_SENSOR_THRESHOLD_JOINS = SENSOR_THRESHOLD_JOIN

_CONNECTIVITY_COLS_SNAPSHOT = f"""
           CASE
             WHEN dlr.created_at IS NOT NULL
              AND dlr.created_at >= (NOW() - INTERVAL {_OFFLINE_THRESHOLD_EXPR} MINUTE) THEN 'online'
             ELSE 'offline'
           END AS connectivity_status,
           {_OFFLINE_THRESHOLD_EXPR} AS effective_offline_threshold_minutes,
"""

_CONNECTIVITY_COLS_GASES = f"""
           CASE
             WHEN gd.created_at IS NOT NULL
              AND gd.created_at >= (NOW() - INTERVAL {_OFFLINE_THRESHOLD_EXPR} MINUTE) THEN 'online'
             ELSE 'offline'
           END AS connectivity_status,
           {_OFFLINE_THRESHOLD_EXPR} AS effective_offline_threshold_minutes,
"""

_GAS_THRESHOLD_COLS = """
           COALESCE(sm.nh3_critical_ppm, aps.nh3_critical_ppm, %s) AS effective_nh3_max,
           COALESCE(sm.h2s_critical_ppm, aps.h2s_critical_ppm, %s) AS effective_h2s_max,
           COALESCE(sm.co2_critical_ppm, aps.co2_critical_ppm, %s) AS effective_co2_max,
           COALESCE(sm.ch4_critical_ppm, aps.ch4_critical_ppm, %s) AS effective_ch4_max,
           COALESCE(sm.nh3_warning_ppm, aps.nh3_warning_ppm) AS effective_nh3_warning,
           COALESCE(sm.h2s_warning_ppm, aps.h2s_warning_ppm) AS effective_h2s_warning,
           COALESCE(sm.co2_warning_ppm, aps.co2_warning_ppm) AS effective_co2_warning,
           COALESCE(sm.ch4_warning_ppm, aps.ch4_warning_ppm) AS effective_ch4_warning,
           -- Water bands come from sensor_master only, with the env default as the
           -- floor. app_settings is deliberately NOT consulted here: its water
           -- columns are unverified against the live schema, and a missing column
           -- would hard-fail every status query rather than degrade.
           COALESCE(sm.water_low_pct, %s) AS effective_water_low,
           sm.water_critical_pct AS effective_water_critical,
"""


def _default_offline_threshold_minutes() -> int:
    return get_settings().tms_sensor_offline_minutes


def _status_query_defaults() -> tuple[int, float, float, float, float, float]:
    s = get_settings()
    return (
        s.tms_sensor_offline_minutes,
        s.tms_nh3_max,
        s.tms_h2s_max,
        s.tms_co2_max,
        s.tms_ch4_max,
        s.tms_water_low,
    )


def _status_query_params(
    defaults: tuple[int, float, float, float, float, float],
    extra: tuple[Any, ...],
) -> tuple[Any, ...]:
    offline, nh3, h2s, co2, ch4, water_low = defaults
    return (offline, offline, nh3, h2s, co2, ch4, water_low, *extra)


def _place_sensor_clause(place: "dict | None") -> tuple[str, tuple]:
    """Narrow the sensor dimension to a place the user named.

    Relies on the org aliases (ol / ar / t) that SENSOR_THRESHOLD_JOIN already
    puts in the FROM clause, so this costs no extra join. Filtering here rather
    than in Python matters: the query is row-capped, so a Python filter would
    silently drop a place's sensors that fell outside the cap.
    """
    if not place or not place.get("matched"):
        return "", ()
    clauses: list[str] = []
    params: list[Any] = []
    for key, column in (("company_ids", "ol.company_id"), ("location_ids", "ol.id"),
                        ("area_ids", "ar.id"), ("toilet_ids", "t.id"),
                        ("sensor_ids", "sm.id")):
        ids = sorted(place.get(key) or ())
        if ids:
            clauses.append(f"{column} IN ({', '.join(['%s'] * len(ids))})")
            params.extend(ids)
    if not clauses:
        return "", ()
    return f" AND ({' OR '.join(clauses)}) ", tuple(params)


def _place_cache_key(place: "dict | None"):
    """Stable fingerprint for the query cache.

    Without this a filtered result would be served to a later unfiltered
    question (and vice versa) - a correctness bug, not a performance one.
    """
    if not place or not place.get("matched"):
        return None
    return tuple(
        (key, tuple(sorted(place.get(key) or ())))
        for key in ("company_ids", "location_ids", "area_ids", "toilet_ids", "sensor_ids")
        if place.get(key)
    )


def _fetch_latest_from_snapshot(
    limit: int,
    scope: "UserScope | None",
    defaults: tuple[int, float, float, float, float, float],
    place: "dict | None" = None,
) -> List[Dict[str, Any]]:
    scope_sql, scope_params = _sensor_scope_clause(scope)
    place_sql, place_params = _place_sensor_clause(place)
    max_rows = max(1, min(limit, get_settings().tms_latest_status_max))
    sql = """
    SELECT sm.id AS sensor_id, sm.device_id, sm.name, sm.location, sm.zone, sm.ward, sm.tank_height_cm,
           ol.id AS site_id, ol.name AS site_name,
           ar.id AS org_area_id, ar.name AS area_name,
           t.id AS toilet_id, t.name AS toilet_name,
           sm.active AS sensor_active,
           dlr.created_at,
           TIMESTAMPDIFF(MINUTE, dlr.created_at, NOW()) AS minutes_since_last_reading,
    """ + _CONNECTIVITY_COLS_SNAPSHOT + _GAS_THRESHOLD_COLS + """
           dlr.nh3, dlr.h2s, dlr.co2, dlr.ch4, dlr.water, dlr.person_count,
           dlr.last_clean_at, dlr.last_clean_rfid,
           dlr.last_clean_rfid AS cleaner_rfid,
           cm.first_name AS cleaner_first_name, cm.last_name AS cleaner_last_name,
    """ + _WATER_TANK_PCT_DLR + """
    FROM sensor_master sm
    """ + _SENSOR_THRESHOLD_JOINS + """
    LEFT JOIN device_latest_reading dlr ON dlr.device_id = sm.device_id
    LEFT JOIN cleaner_master cm ON cm.rfid = dlr.last_clean_rfid
    WHERE sm.active = b'1'
    """ + scope_sql + place_sql + """
    ORDER BY dlr.created_at IS NULL, dlr.created_at DESC, sm.id ASC
    LIMIT %s
    """
    return run_query(
        sql,
        _status_query_params(defaults, (*scope_params, *place_params, max_rows)),
    )


def _fetch_latest_from_gases_data(
    limit: int,
    scope: "UserScope | None",
    defaults: tuple[int, float, float, float, float, float],
    place: "dict | None" = None,
) -> List[Dict[str, Any]]:
    scope_sql, scope_params = _sensor_scope_clause(scope)
    place_sql, place_params = _place_sensor_clause(place)
    gases_scope_sql, gases_scope_params = _fact_scope_clause(scope, "device_id", "created_at")
    max_rows = max(1, min(limit, get_settings().tms_latest_status_max))
    sql = """
    SELECT sm.id AS sensor_id, sm.device_id, sm.name, sm.location, sm.zone, sm.ward, sm.tank_height_cm,
           ol.id AS site_id, ol.name AS site_name,
           ar.id AS org_area_id, ar.name AS area_name,
           t.id AS toilet_id, t.name AS toilet_name,
           sm.active AS sensor_active,
           gd.created_at,
           TIMESTAMPDIFF(MINUTE, gd.created_at, NOW()) AS minutes_since_last_reading,
    """ + _CONNECTIVITY_COLS_GASES + _GAS_THRESHOLD_COLS + """
           gd.nh3, gd.h2s, gd.co2, gd.ch4, gd.water, gd.person_count,
           gc.last_clean_at, gc.last_clean_rfid,
           cd.cleaner_rfid, cd.cleaner_first_name, cd.cleaner_last_name,
           cd.cleaner_last_in_time, cd.cleaner_last_out_time, cd.cleaner_last_minutes,
    """ + _WATER_TANK_PCT + """
    FROM sensor_master sm
    """ + _SENSOR_THRESHOLD_JOINS + """
    LEFT JOIN (
      SELECT g1.*
      FROM gases_data g1
      JOIN (
        SELECT device_id, MAX(created_at) AS max_time
        FROM gases_data
        WHERE 1=1
    """ + gases_scope_sql + """
        GROUP BY device_id
      ) latest ON latest.device_id = g1.device_id AND latest.max_time = g1.created_at
    ) gd ON gd.device_id = sm.device_id
    LEFT JOIN (
      SELECT g3.device_id, g3.created_at AS last_clean_at, g3.rfid AS last_clean_rfid
      FROM gases_data g3
      JOIN (
        SELECT device_id, MAX(created_at) AS max_clean_time
        FROM gases_data
        WHERE rfid IS NOT NULL
    """ + gases_scope_sql + """
        GROUP BY device_id
      ) g4 ON g4.device_id = g3.device_id AND g4.max_clean_time = g3.created_at
      WHERE g3.rfid IS NOT NULL
    ) gc ON gc.device_id = sm.device_id
    LEFT JOIN (
      -- Alias is `cl_latest`, not `t`: the outer query now joins `toilets t` for
      -- the site/area/toilet names, and two `t` aliases in one statement is at
      -- best confusing and at worst a "Not unique table/alias" error.
      SELECT cl_latest.device_id,
             cl_latest.rfid AS cleaner_rfid,
             cl_latest.in_time AS cleaner_last_in_time,
             cl_latest.out_time AS cleaner_last_out_time,
             cl_latest.total_minutes AS cleaner_last_minutes,
             cm.first_name AS cleaner_first_name,
             cm.last_name AS cleaner_last_name
      FROM (
        SELECT d.device_id, cl.rfid, cl.in_time, cl.out_time, cl.total_minutes,
               ROW_NUMBER() OVER (PARTITION BY d.device_id ORDER BY cl.in_time DESC) AS rn
        FROM (
          SELECT DISTINCT device_id, rfid
          FROM gases_data
          WHERE rfid IS NOT NULL
    """ + gases_scope_sql + """
        ) d
        JOIN cleaner_log cl ON cl.rfid = d.rfid
      ) cl_latest
      LEFT JOIN cleaner_master cm ON cm.rfid = cl_latest.rfid
      WHERE cl_latest.rn = 1
    ) cd ON cd.device_id = sm.device_id
    WHERE sm.active = b'1'
    """ + scope_sql + place_sql + """
    ORDER BY gd.created_at IS NULL, gd.created_at DESC, sm.id ASC
    LIMIT %s
    """
    params: tuple[Any, ...] = _status_query_params(
        defaults,
        (
            *gases_scope_params,
            *gases_scope_params,
            *gases_scope_params,
            *scope_params,
            *place_params,
            max_rows,
        ),
    )
    return run_query(sql, params)


def _fetch_latest_sensor_status(
    limit: int,
    scope: "UserScope | None",
    defaults: tuple[int, float, float, float, float, float],
    place: "dict | None" = None,
) -> List[Dict[str, Any]]:
    if has_device_latest_reading_table():
        return _fetch_latest_from_snapshot(limit, scope, defaults, place)
    return _fetch_latest_from_gases_data(limit, scope, defaults, place)


def get_latest_sensor_status(
    limit: int = 20,
    scope: "UserScope | None" = None,
    place: "dict | None" = None,
) -> List[Dict[str, Any]]:
    settings = get_settings()
    scoped = scope
    defaults = _status_query_defaults()
    max_rows = max(1, min(limit, settings.tms_latest_status_max))
    ttl = settings.tms_query_cache_ttl_sec
    use_snapshot = has_device_latest_reading_table()
    scope_key = (
        "*" if scoped is None or scoped.unrestricted else tuple(sorted(scoped.sensor_ids))
    )
    # v4: the key now carries the place filter. Without it, a filtered result
    # would be served to a later unfiltered question.
    return cache_get_or_set(
        ("latest_status_v4", use_snapshot, scope_key, max_rows, defaults,
         _place_cache_key(place)),
        ttl,
        lambda: _fetch_latest_sensor_status(max_rows, scoped, defaults, place),
    )


def get_water_trend(
    device_id: str, points: int = 120, scope: "UserScope | None" = None
) -> List[Dict[str, Any]]:
    gsql, gparams = _fact_scope_clause(scope, "device_id", "created_at")
    if gsql.strip() == "AND 1=0":
        return []
    sql = """
    SELECT created_at, water
    FROM gases_data
    WHERE device_id = %s
    """ + gsql + """
    ORDER BY created_at DESC
    LIMIT %s
    """
    return run_query(sql, (device_id, *gparams, max(10, min(points, 2000))))


def get_gas_series(
    device_id: str, points: int = 240, scope: "UserScope | None" = None
) -> List[Dict[str, Any]]:
    gsql, gparams = _fact_scope_clause(scope, "device_id", "created_at")
    if gsql.strip() == "AND 1=0":
        return []
    sql = """
    SELECT created_at, nh3, h2s, co2, ch4, mos, person_count, water
    FROM gases_data
    WHERE device_id = %s
    """ + gsql + """
    ORDER BY created_at DESC
    LIMIT %s
    """
    return run_query(sql, (device_id, *gparams, max(10, min(points, 3000))))


def get_gases_by_date(
    date_yyyy_mm_dd: str, scope: "UserScope | None" = None
) -> List[Dict[str, Any]]:
    max_devices = get_settings().tms_gases_max_devices
    scope_sql, scope_params = _sensor_scope_clause(scope)
    gsql, gparams = _fact_scope_clause(scope, "device_id", "created_at")
    sql = """
    SELECT sm.id AS sensor_id, sm.device_id, sm.name, sm.location, sm.zone, sm.ward,
           sm.tank_height_cm,
           gd.created_at, gd.nh3, gd.h2s, gd.co2, gd.ch4, gd.water, gd.person_count,
    """ + _WATER_TANK_PCT + """,
           stats.reading_count, stats.avg_nh3, stats.avg_h2s, stats.avg_co2, stats.avg_ch4
    FROM sensor_master sm
    INNER JOIN (
      SELECT g.*
      FROM gases_data g
      INNER JOIN (
        SELECT device_id, MAX(created_at) AS max_time
        FROM gases_data
        WHERE DATE(created_at) = %s
    """ + gsql + """
        GROUP BY device_id
      ) lm ON g.device_id = lm.device_id AND g.created_at = lm.max_time
    ) gd ON gd.device_id = sm.device_id
    INNER JOIN (
      SELECT device_id, COUNT(*) AS reading_count,
             AVG(nh3) AS avg_nh3, AVG(h2s) AS avg_h2s,
             AVG(co2) AS avg_co2, AVG(ch4) AS avg_ch4
      FROM gases_data
      WHERE DATE(created_at) = %s
    """ + gsql + """
      GROUP BY device_id
    ) stats ON stats.device_id = sm.device_id
    WHERE sm.active = b'1'
    """ + scope_sql + """
    ORDER BY sm.id ASC
    LIMIT %s
    """
    return run_query(
        sql,
        (date_yyyy_mm_dd, *gparams, date_yyyy_mm_dd, *gparams, *scope_params, max_devices),
    )


def get_gases_within_minutes(
    minutes: int, scope: "UserScope | None" = None
) -> List[Dict[str, Any]]:
    minutes = max(1, int(minutes))
    max_devices = get_settings().tms_gases_max_devices
    scope_sql, scope_params = _sensor_scope_clause(scope)
    gsql, gparams = _fact_scope_clause(scope, "device_id", "created_at")
    sql = """
    SELECT sm.id AS sensor_id, sm.device_id, sm.name, sm.location, sm.zone, sm.ward,
           sm.tank_height_cm,
           gd.created_at, gd.nh3, gd.h2s, gd.co2, gd.ch4, gd.water, gd.person_count,
    """ + _WATER_TANK_PCT + """,
           stats.reading_count, stats.avg_nh3, stats.avg_h2s, stats.avg_co2, stats.avg_ch4
    FROM sensor_master sm
    INNER JOIN (
      SELECT g.*
      FROM gases_data g
      INNER JOIN (
        SELECT device_id, MAX(created_at) AS max_time
        FROM gases_data
        WHERE created_at >= (NOW() - INTERVAL %s MINUTE)
    """ + gsql + """
        GROUP BY device_id
      ) lm ON g.device_id = lm.device_id AND g.created_at = lm.max_time
    ) gd ON gd.device_id = sm.device_id
    INNER JOIN (
      SELECT device_id, COUNT(*) AS reading_count,
             AVG(nh3) AS avg_nh3, AVG(h2s) AS avg_h2s,
             AVG(co2) AS avg_co2, AVG(ch4) AS avg_ch4
      FROM gases_data
      WHERE created_at >= (NOW() - INTERVAL %s MINUTE)
    """ + gsql + """
      GROUP BY device_id
    ) stats ON stats.device_id = sm.device_id
    WHERE sm.active = b'1'
    """ + scope_sql + """
    ORDER BY sm.id ASC
    LIMIT %s
    """
    return run_query(
        sql, (minutes, *gparams, minutes, *gparams, *scope_params, max_devices)
    )


def get_data_entry_rate(
    sample_size: int = 60, scope: "UserScope | None" = None
) -> List[Dict[str, Any]]:
    """Average/min/max seconds between consecutive gases_data rows per device.

    Computed from the most recent `sample_size` rows per device so transient
    gaps do not skew the baseline. Joins sensor_master to include device name
    and only considers active devices.
    """
    sample_size = max(5, min(int(sample_size), 500))
    scope_sql, scope_params = _sensor_scope_clause(scope)

    sql = """
    SELECT sm.id AS sensor_id, sm.device_id, sm.name,
           ROUND(AVG(gap_sec), 1) AS avg_seconds,
           MIN(gap_sec) AS min_seconds,
           MAX(gap_sec) AS max_seconds,
           COUNT(*) AS sample_gaps,
           MAX(created_at) AS latest_at
    FROM (
        SELECT r.device_id, r.created_at,
               TIMESTAMPDIFF(
                   SECOND,
                   LAG(r.created_at) OVER (PARTITION BY r.device_id ORDER BY r.created_at),
                   r.created_at
               ) AS gap_sec
        FROM (
            SELECT device_id, created_at,
                   ROW_NUMBER() OVER (
                       PARTITION BY device_id ORDER BY created_at DESC
                   ) AS rn
            FROM gases_data
        ) r
        WHERE r.rn <= %s
    ) t
    JOIN sensor_master sm ON sm.device_id = t.device_id
    WHERE t.gap_sec IS NOT NULL
      AND sm.active = b'1'
    """ + scope_sql + """
    GROUP BY sm.id, sm.device_id, sm.name
    ORDER BY sm.id ASC
    """
    return run_query(sql, (sample_size, *scope_params))


def get_unresolved_feedback(limit: int = 50, scope: "UserScope | None" = None) -> List[Dict[str, Any]]:
    scope_sql, scope_params = _fact_scope_clause(scope, "device_id", "created_at")
    sql = """
    SELECT id, device_id, rating, cleanliness_level, comment, status, created_at, assigned_to
    FROM toilet_feedback
    WHERE status <> 'RESOLVED'
    """ + scope_sql + """
    ORDER BY created_at DESC
    LIMIT %s
    """
    return run_query(sql, (*scope_params, max(1, min(limit, 200))))


def get_cleaner_roster(scope: "UserScope | None" = None) -> List[Dict[str, Any]]:
    """Full cleaner roster from cleaner_master, with activity rolled up from cleaner_log.

    Answers "list all cleaners" — a roster question, which cleaner_daily_report
    cannot serve because it filters cleaner_log to a single date. Cleaners with no
    check-ins are still returned (total_check_ins=0, last_seen=None) so an empty
    log never reads as "there are no cleaners".
    """
    # Scope lives in the JOIN, not WHERE, so cleaners with no log rows still appear.
    scope_sql, scope_params = _fact_scope_clause(scope, "cl.device_id", "cl.in_time")
    sql = """
    SELECT cm.id,
           TRIM(CONCAT(COALESCE(cm.first_name, ''), ' ', COALESCE(cm.last_name, ''))) AS name,
           cm.rfid,
           COUNT(cl.id) AS total_check_ins,
           MAX(cl.in_time) AS last_seen,
           -- Rows whose out_time precedes in_time carry a negative duration and
           -- were being summed as if real, producing totals like "-27 minutes"
           -- reported to the user as fact. They are excluded from the total and
           -- counted separately so the answer can say the data is broken instead
           -- of quoting an impossible number.
           COALESCE(SUM(CASE WHEN cl.total_minutes >= 0
                             THEN cl.total_minutes ELSE 0 END), 0) AS total_minutes,
           COALESCE(SUM(CASE WHEN cl.total_minutes < 0
                             THEN 1 ELSE 0 END), 0) AS suspect_duration_rows
    FROM cleaner_master cm
    LEFT JOIN cleaner_log cl ON cl.rfid = cm.rfid
    """ + scope_sql + """
    GROUP BY cm.id, cm.first_name, cm.last_name, cm.rfid
    ORDER BY last_seen DESC, name ASC
    """
    return run_query(sql, scope_params)


def get_cleaner_daily_report(date_yyyy_mm_dd: str, scope: "UserScope | None" = None) -> List[Dict[str, Any]]:
    scope_sql, scope_params = _fact_scope_clause(scope, "g.device_id", "g.created_at")
    sql = """
    SELECT cm.first_name, cm.last_name, cm.rfid,
           cl.in_time, cl.out_time, cl.total_minutes, g.device_id
    FROM cleaner_log cl
    LEFT JOIN cleaner_master cm ON cm.rfid = cl.rfid
    LEFT JOIN gases_data g ON g.rfid = cl.rfid AND DATE(g.created_at) = DATE(cl.in_time)
    WHERE DATE(cl.in_time) = %s
    """ + scope_sql + """
    ORDER BY cl.in_time ASC
    """
    return run_query(sql, (date_yyyy_mm_dd, *scope_params))


def get_data_redundancy_report(scope: "UserScope | None" = None) -> Dict[str, Any]:
    """Counts duplicate / redundant rows in the main tables.

    Returns a dict with per-table totals and duplicate groups so the chat
    can explain "data redundancy" concretely instead of saying "no data".
    Uses RBAC scope for device-bearing tables when supplied.
    """
    scoped = scope
    gd_where, gd_params = _fact_scope_clause(scoped, "device_id", "created_at")
    # helper emits a leading AND; these are standalone WHEREs
    gd_scope = f" WHERE 1=1 {gd_where} " if gd_where else ""

    def _first(rows: List[Dict[str, Any]], key: str) -> int:
        if not rows:
            return 0
        v = rows[0].get(key)
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    # gases_data: total rows vs distinct (device_id, created_at)
    gd_total = _first(run_query(f"SELECT COUNT(*) AS c FROM gases_data{gd_scope}", gd_params), "c")
    gd_distinct = _first(
        run_query(
            f"SELECT COUNT(*) AS c FROM (SELECT DISTINCT device_id, created_at FROM gases_data{gd_scope}) t",
            gd_params,
        ),
        "c",
    )
    gd_dup_groups = _first(
        run_query(
            f"""SELECT COUNT(*) AS c FROM (
                  SELECT device_id, created_at, COUNT(*) n
                  FROM gases_data{gd_scope}
                  GROUP BY device_id, created_at
                  HAVING n > 1
                ) t""",
            gd_params,
        ),
        "c",
    )

    # cleaner_log: total rows vs distinct (rfid, in_time)
    cl_total = _first(run_query("SELECT COUNT(*) AS c FROM cleaner_log", ()), "c")
    cl_distinct = _first(
        run_query(
            "SELECT COUNT(*) AS c FROM (SELECT DISTINCT rfid, in_time FROM cleaner_log) t",
            (),
        ),
        "c",
    )
    cl_dup_groups = _first(
        run_query(
            """SELECT COUNT(*) AS c FROM (
                 SELECT rfid, in_time, COUNT(*) n
                 FROM cleaner_log
                 GROUP BY rfid, in_time
                 HAVING n > 1
               ) t""",
            (),
        ),
        "c",
    )

    # sensor_master: duplicate device_ids (should be unique)
    sm_total = _first(run_query("SELECT COUNT(*) AS c FROM sensor_master", ()), "c")
    sm_dup_devices = _first(
        run_query(
            """SELECT COUNT(*) AS c FROM (
                 SELECT device_id, COUNT(*) n
                 FROM sensor_master
                 WHERE device_id IS NOT NULL
                 GROUP BY device_id
                 HAVING n > 1
               ) t""",
            (),
        ),
        "c",
    )

    # toilet_feedback: duplicate (device_id, comment, created_at)
    tf_total = _first(run_query("SELECT COUNT(*) AS c FROM toilet_feedback", ()), "c")
    tf_dup_groups = _first(
        run_query(
            """SELECT COUNT(*) AS c FROM (
                 SELECT device_id, comment, created_at, COUNT(*) n
                 FROM toilet_feedback
                 GROUP BY device_id, comment, created_at
                 HAVING n > 1
               ) t""",
            (),
        ),
        "c",
    )

    return {
        "gases_data": {
            "total_rows": gd_total,
            "distinct_device_time": gd_distinct,
            "redundant_rows": max(0, gd_total - gd_distinct),
            "duplicate_groups": gd_dup_groups,
        },
        "cleaner_log": {
            "total_rows": cl_total,
            "distinct_rfid_time": cl_distinct,
            "redundant_rows": max(0, cl_total - cl_distinct),
            "duplicate_groups": cl_dup_groups,
        },
        "sensor_master": {
            "total_rows": sm_total,
            "duplicate_device_ids": sm_dup_devices,
        },
        "toilet_feedback": {
            "total_rows": tf_total,
            "duplicate_groups": tf_dup_groups,
        },
    }


def _water_histories_batch(
    device_ids: List[str], points_per: int
) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """One query for all devices (MySQL 8+). Returns None to signal fallback."""
    if not device_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(device_ids))
    sql = f"""
    SELECT device_id, created_at, water FROM (
      SELECT device_id, created_at, water,
        ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY created_at DESC) AS rn
      FROM gases_data
      WHERE device_id IN ({placeholders})
    ) t
    WHERE t.rn <= %s
    ORDER BY device_id, created_at DESC
    """
    try:
        rows = run_query(sql, (*tuple(device_ids), points_per))
    except Exception:
        return None
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        did = str(r.get("device_id") or "")
        if not did:
            continue
        out.setdefault(did, []).append({"created_at": r["created_at"], "water": r.get("water")})
    return out


def get_water_histories_for_devices(
    device_ids: List[str], points_per: int = 25, scope: "UserScope | None" = None
) -> Dict[str, List[Dict[str, Any]]]:
    """Per-device recent rows for rapid-drop detection (bounded device count)."""
    allowed = None if scope is None or scope.unrestricted else set(scope.device_ids)
    ids = [d for d in device_ids if allowed is None or d in allowed]
    if not ids:
        return {}

    batched = _water_histories_batch(ids, points_per)
    if batched is not None:
        return batched

    out: Dict[str, List[Dict[str, Any]]] = {}
    for did in ids:
        out[did] = get_water_trend(did, points=points_per, scope=scope)
    return out
