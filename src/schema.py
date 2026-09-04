"""SINGLE SOURCE OF TRUTH for how the chatbot understands the database.

When the database schema changes, THIS FILE IS THE ONLY ONE THAT NEEDS EDITING.
Everything schema-shaped lives here:

    * which tables exist and how each one is tied to a tenant  (SCOPE RULES)
    * which tables/columns must never be exposed               (BLOCKED / SENSITIVE)
    * which tables are hidden from the model's schema listing  (HIDDEN_FROM_MODEL)
    * the org-hierarchy join used by scope/catalog/db_tools    (JOIN FRAGMENTS)
    * live introspection helpers                               (describe_schema...)
    * a drift check that fails loudly when reality moves       (validate)

Consumers import from here and hold no schema knowledge of their own:
    sql_guard.py   - scope rules, blocked tables, sensitive columns
    tools/sql_tools.py - re-exports introspection for backwards compatibility
    scope.py, catalog.py, tools/db_tools.py - join fragments

Nothing here hardcodes *data* (no company names, device ids or user ids); it
describes the shape of the schema only, and `validate()` proves that description
still matches the live database.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from config import get_settings
from db import run_query
from logging_setup import get_logger

_LOG = get_logger("schema")


# --------------------------------------------------------------------------- #
# 1. Tables that must never be readable through the assistant
# --------------------------------------------------------------------------- #
BLOCKED_TABLES = frozenset({"password_otp"})

# Columns stripped from results for every role, including admins.
SENSITIVE_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "users": ("password",),
}


# --------------------------------------------------------------------------- #
# 2. Tenant boundaries
# --------------------------------------------------------------------------- #
# Fact tables keyed only by device_id. Value = the timestamp column that decides
# WHICH sensor installation (and therefore which tenant) owns a row, because
# sensor_master.device_id is reused across sites over time.
DEVICE_TIME_TABLES: Dict[str, str] = {
    "gases_data": "created_at",
    "cleaner_log": "in_time",
    "cleaner_log_rejected": "created_at",
    "toilet_feedback": "created_at",
}

# Dimension tables scoped by a plain id set drawn from the resolved UserScope.
# table -> (column, UserScope attribute holding the permitted ids)
ID_TABLES: Dict[str, Tuple[str, str]] = {
    "sensor_master": ("id", "sensor_ids"),
    "toilets": ("id", "toilet_ids"),
    "areas": ("id", "area_ids"),
    "org_locations": ("id", "location_ids"),
    "companies": ("id", "company_ids"),
    "users": ("company_id", "company_ids"),
    # active_alarm / historical_alarm moved to INDIRECT_TABLES below: scoping them
    # by company_id leaked every toilet in the tenant to an area-granted user.
    "toilet_live_status": ("company_id", "company_ids"),
    "app_settings": ("tenant_id", "company_ids"),
    "user_company_assignment": ("company_id", "company_ids"),
    "user_scope_assignment": ("company_id", "company_ids"),
}

# A toilet the user may see, derived from their RAW GRANTS rather than from the
# sensors they own. Two reasons it cannot use UserScope.toilet_ids:
#   * that set is built only from sensor installation windows (scope.py), so a
#     directly-granted toilet with no sensor yet is missing from it;
#   * a company or location grant must still cover such a toilet.
TOILET_SCOPE_SUBQUERY = (
    "SELECT t2.id FROM toilets t2"
    " LEFT JOIN areas a2 ON a2.id = t2.area_id"
    " LEFT JOIN org_locations ol2 ON ol2.id = a2.location_id"
    " WHERE {toilet_grants}"
)

# Tables with no direct tenant column, reached through a scoped sub-select.
# table -> (column, SQL template returning the permitted values)
# Template placeholders: {device_time} {company_ids} {sensor_ids} {toilet_grants}
INDIRECT_TABLES: Dict[str, Tuple[str, str]] = {
    "cleaner_master": (
        "rfid",
        "SELECT DISTINCT rfid FROM cleaner_log WHERE {device_time}",
    ),
    # Scoped by toilet, NOT by company. active_alarm.company_id is the tenant, and
    # UserScope.company_ids is derived from the user's sensors' company - so
    # `company_id IN (...)` returned every toilet in the tenant to a user granted
    # a single area. Every other table in this system is scoped precisely.
    "active_alarm": ("toilet_id", TOILET_SCOPE_SUBQUERY),
    "historical_alarm": ("toilet_id", TOILET_SCOPE_SUBQUERY),
    "cleaner_user_link": (
        "user_id",
        "SELECT id FROM users WHERE company_id IN ({company_ids})",
    ),
    "user_location_assignment": (
        "location_id",
        "SELECT id FROM org_locations WHERE company_id IN ({company_ids})",
    ),
    "user_sensor_assignment": (
        "sensor_id",
        "SELECT sm.id FROM sensor_master sm WHERE sm.id IN ({sensor_ids})",
    ),
}


def scoped_tables() -> frozenset:
    """Every table this file knows how to constrain to a tenant."""
    return frozenset(DEVICE_TIME_TABLES) | frozenset(ID_TABLES) | frozenset(INDIRECT_TABLES)


# --------------------------------------------------------------------------- #
# 3. Org-hierarchy joins
# --------------------------------------------------------------------------- #
# Canonical chain sensor -> toilet -> area -> location (-> company).
# sensor_master.area_id is NULL in practice, so the area is reached through the
# toilet; COALESCE keeps both paths working.
SENSOR_ORG_JOIN = """
    LEFT JOIN toilets t        ON t.id  = sm.toilet_id
    LEFT JOIN areas a          ON a.id  = COALESCE(sm.area_id, t.area_id)
    LEFT JOIN org_locations ol ON ol.id = a.location_id
"""

SENSOR_ORG_JOIN_WITH_COMPANY = SENSOR_ORG_JOIN + """
    LEFT JOIN companies c      ON c.id  = ol.company_id
"""

# Same chain but with the `ar` alias and per-tenant threshold settings, as used
# by the curated status queries.
SENSOR_THRESHOLD_JOIN = """
    LEFT JOIN toilets t ON t.id = sm.toilet_id
    LEFT JOIN areas ar ON ar.id = COALESCE(sm.area_id, t.area_id)
    LEFT JOIN org_locations ol ON ol.id = ar.location_id
    LEFT JOIN app_settings aps ON aps.tenant_id = ol.company_id
"""

# Top-down chain used to enumerate the org tree including entities that own no
# sensor yet (a new site, an empty area).
ORG_TREE_JOIN = """
    FROM companies c
    LEFT JOIN org_locations ol ON ol.company_id = c.id
    LEFT JOIN areas a          ON a.location_id = ol.id
    LEFT JOIN toilets t        ON t.area_id     = a.id
"""

# Optional snapshot table created by migrations/001_scale_performance.sql. Absent
# on deployments where the migration has not run; callers must degrade.
OPTIONAL_TABLES = frozenset({"device_latest_reading"})


# --------------------------------------------------------------------------- #
# 4. Live introspection
# --------------------------------------------------------------------------- #
_SCHEMA_CACHE: Optional[str] = None
_COMPACT_CACHE: Optional[str] = None
_COLUMNS_CACHE: Dict[str, List[str]] = {}
_RELATIONS_CACHE: Optional[str] = None
_TABLES_CACHE: Optional[frozenset] = None


def reset_cache() -> None:
    """Drop cached introspection. Call after a migration."""
    global _SCHEMA_CACHE, _COMPACT_CACHE, _TABLES_CACHE, _RELATIONS_CACHE
    _SCHEMA_CACHE = None
    _COMPACT_CACHE = None
    _TABLES_CACHE = None
    _RELATIONS_CACHE = None
    _COLUMNS_CACHE.clear()


def live_tables(refresh: bool = False) -> frozenset:
    """Table names present in the database right now."""
    global _TABLES_CACHE
    if _TABLES_CACHE is not None and not refresh:
        return _TABLES_CACHE
    rows = run_query(
        "SELECT TABLE_NAME t FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = %s",
        (get_settings().db_name,),
    )
    _TABLES_CACHE = frozenset(str(r["t"]).lower() for r in rows)
    return _TABLES_CACHE


def table_columns(table: str) -> List[str]:
    """Column names for one table, introspected live and cached per process."""
    key = table.lower()
    cached = _COLUMNS_CACHE.get(key)
    if cached is not None:
        return cached
    rows = run_query(
        """
        SELECT COLUMN_NAME
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        ORDER BY ORDINAL_POSITION
        """,
        (get_settings().db_name, table),
    )
    cols = [str(r["COLUMN_NAME"]) for r in rows]
    _COLUMNS_CACHE[key] = cols
    return cols


def describe_schema(refresh: bool = False) -> str:
    """Full live schema, one line per table: ``table(col type, col type, ...)``."""
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is not None and not refresh:
        return _SCHEMA_CACHE

    rows = run_query(
        """
        SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME, ORDINAL_POSITION
        """,
        (get_settings().db_name,),
    )
    tables: Dict[str, List[str]] = {}
    for r in rows:
        tables.setdefault(str(r["TABLE_NAME"]), []).append(
            f"{r['COLUMN_NAME']} {r['DATA_TYPE']}"
        )
    lines = [f"{name}({', '.join(cols)})" for name, cols in tables.items()]
    _SCHEMA_CACHE = "\n".join(lines) if lines else "(no tables found)"
    return _SCHEMA_CACHE


# sensor_master carries no company_id or location_id: the org path is
# sensor -> toilet -> area -> org_locations -> companies. Without this the model
# invents `sensor_master.company_id`, the query errors, and (worse) the empty
# result reads like "there are no sensors".
_JOIN_HINTS = """
Joining sensors to the org hierarchy (sensor_master has NO company_id/location_id):
  sensor_master sm
    LEFT JOIN toilets t        ON t.id  = sm.toilet_id
    LEFT JOIN areas a          ON a.id  = COALESCE(sm.area_id, t.area_id)
    LEFT JOIN org_locations ol ON ol.id = a.location_id
    LEFT JOIN companies c      ON c.id  = ol.company_id
Facts (gases_data, cleaner_log, toilet_feedback) join to sensors on device_id only.
Alarms: active_alarm is CURRENT state (UNIQUE(toilet_id), one row per toilet, no
history); historical_alarm holds cleared alarms (cleared_at, clear_reason). Both
carry company_id + toilet_id but NO sensor_id/area_id/location_id - reach the org
tree via toilet_id -> toilets.id -> areas -> org_locations. Prefer the
current_alerts / alert_history tools; they scope and group these correctly.
"""


def describe_relationships(refresh: bool = False) -> str:
    """Foreign keys as the database declares them.

    Column names alone do not tell the model how tables connect, so it guesses -
    and a guessed join is a query error, which then gets misread as "no data".
    """
    global _RELATIONS_CACHE
    if _RELATIONS_CACHE is not None and not refresh:
        return _RELATIONS_CACHE
    rows = run_query(
        """
        SELECT TABLE_NAME t, COLUMN_NAME c,
               REFERENCED_TABLE_NAME rt, REFERENCED_COLUMN_NAME rc
        FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY TABLE_NAME, COLUMN_NAME
        """,
        (get_settings().db_name,),
    )
    hidden = hidden_from_model()
    lines = [
        f"{r['t']}.{r['c']} -> {r['rt']}.{r['rc']}"
        for r in rows
        if str(r["t"]).lower() not in hidden and str(r["rt"]).lower() not in hidden
    ]
    _RELATIONS_CACHE = "\n".join(lines)
    return _RELATIONS_CACHE


def hidden_from_model() -> frozenset:
    """Tables kept out of the model's schema listing.

    Always hides what the SQL guard blocks outright (no reason to advertise a
    table the model can never read), plus anything named in
    ``TMS_SCHEMA_EXCLUDE_TABLES``.
    """
    return BLOCKED_TABLES | frozenset(get_settings().tms_schema_exclude_tables)


def describe_schema_compact(refresh: bool = False) -> str:
    """Schema shown to the model: the live schema minus hidden tables.

    Derived from the database, never from a hardcoded table list. The previous
    implementation carried a literal 10-table set that predated the org
    hierarchy, so `companies`, `org_locations` and `areas` were invisible to the
    model and it answered "how many companies" by counting DISTINCT company_id
    in `users` instead - undercounting any company with no users.
    """
    global _COMPACT_CACHE
    if _COMPACT_CACHE is not None and not refresh:
        return _COMPACT_CACHE

    hidden = hidden_from_model()
    lines = [
        line
        for line in describe_schema(refresh=refresh).splitlines()
        if line.split("(", 1)[0].lower() not in hidden
    ]
    body = "\n".join(lines) if lines else "(no tables visible)"

    # Column names alone do not say how tables connect, so the model guesses -
    # and a guessed join is a SQL error, which then reads to it like "no rows".
    try:
        rels = describe_relationships(refresh=refresh)
    except Exception as exc:  # relationships are best-effort context
        _LOG.warning("relationship introspection failed: %s", exc)
        rels = ""
    if rels:
        body += "\n\nFOREIGN KEYS:\n" + rels + "\n" + _JOIN_HINTS

    _COMPACT_CACHE = body
    return _COMPACT_CACHE


# --------------------------------------------------------------------------- #
# 5. Drift detection
# --------------------------------------------------------------------------- #
def validate() -> List[str]:
    """Compare this file's description against the live DB.

    Returns human-readable problems; empty list means the description is current.
    Exercised by the test suite so schema drift fails CI instead of surfacing as
    a wrong answer months later.
    """
    problems: List[str] = []
    tables = live_tables(refresh=True)
    known = scoped_tables() | BLOCKED_TABLES

    for tbl in sorted(tables - known - OPTIONAL_TABLES):
        problems.append(
            f"table '{tbl}' exists in the DB but has no scope rule; scoped users "
            f"cannot query it (add it to ID_TABLES / DEVICE_TIME_TABLES / "
            f"INDIRECT_TABLES, or to BLOCKED_TABLES)"
        )

    for tbl in sorted(known - tables - OPTIONAL_TABLES):
        problems.append(f"rule declared for '{tbl}', which no longer exists in the DB")

    for tbl, time_col in sorted(DEVICE_TIME_TABLES.items()):
        if tbl not in tables:
            continue
        cols = {c.lower() for c in table_columns(tbl)}
        if "device_id" not in cols:
            problems.append(f"{tbl}: device-scoped but has no device_id column")
        if time_col.lower() not in cols:
            problems.append(f"{tbl}: install-window column '{time_col}' is missing")

    for tbl, (col, _attr) in sorted(ID_TABLES.items()):
        if tbl in tables and col.lower() not in {c.lower() for c in table_columns(tbl)}:
            problems.append(f"{tbl}: scope column '{col}' is missing")

    for tbl, (col, _tpl) in sorted(INDIRECT_TABLES.items()):
        if tbl in tables and col.lower() not in {c.lower() for c in table_columns(tbl)}:
            problems.append(f"{tbl}: indirect scope column '{col}' is missing")

    for tbl, cols in sorted(SENSITIVE_COLUMNS.items()):
        if tbl not in tables:
            continue
        live = {c.lower() for c in table_columns(tbl)}
        for c in cols:
            if c.lower() not in live:
                problems.append(
                    f"{tbl}: sensitive column '{c}' no longer exists (stale redaction rule)"
                )

    return problems


def log_validation() -> List[str]:
    """Run `validate()` and log the outcome. Safe to call at startup."""
    try:
        problems = validate()
    except Exception as exc:
        _LOG.warning("schema validation could not run: %s", exc)
        return []
    for p in problems:
        _LOG.warning("schema drift: %s", p)
    if not problems:
        _LOG.info("schema validation ok (%d tables)", len(live_tables()))
    return problems
