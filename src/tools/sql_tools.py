"""Dynamic schema introspection + guarded read-only SQL.

The DB user is already restricted to ``GRANT SELECT`` at the database level, so
read-only is guaranteed by MySQL. These helpers add application-layer
defense-in-depth (single statement, SELECT-only, keyword blocklist, row caps)
and let the agent discover the schema at runtime instead of relying on
hardcoded table/column knowledge.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from config import get_settings
from db import run_query
from logging_setup import get_logger

_LOG = get_logger("sql_tools")

# Statement must begin with a read-only verb.
_ALLOWED_START = re.compile(r"^\s*(?:select|with)\b", re.IGNORECASE)

# Anything that could mutate data / escape the read-only sandbox.
_FORBIDDEN = re.compile(
    r"\b(?:insert|update|delete|drop|alter|create|truncate|grant|revoke|replace|"
    r"rename|lock|unlock|call|handler|merge|load_file|outfile|dumpfile|load\s+data)\b",
    re.IGNORECASE,
)

_LIMIT_PRESENT = re.compile(r"\blimit\b", re.IGNORECASE)
_LIMIT_VALUE = re.compile(r"\blimit\s+(\d+)\b", re.IGNORECASE)

# Schema knowledge lives in schema.py; these are re-exported so existing callers
# (and any external scripts) keep working after the consolidation.
from schema import (  # noqa: E402
    describe_schema,
    describe_schema_compact,
    reset_cache as reset_schema_cache,
    table_columns,
)

__all__ = [
    "describe_schema",
    "describe_schema_compact",
    "reset_schema_cache",
    "table_columns",
    "run_readonly_sql",
]


def _json(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


def _row_cap() -> int:
    return get_settings().tms_sql_row_cap


def _clamp_limit_in_sql(sql: str) -> str:
    cap = _row_cap()

    def _repl(match: re.Match[str]) -> str:
        return f"LIMIT {min(int(match.group(1)), cap)}"

    return _LIMIT_VALUE.sub(_repl, sql)


def _validate_sql(sql: str) -> str:
    """Return a sanitized SQL string or raise ValueError if it is not safe."""
    if not sql or not sql.strip():
        raise ValueError("Empty SQL.")
    cleaned = sql.strip().rstrip(";").strip()
    # Reject stacked statements (any remaining ';' separates statements).
    if ";" in cleaned:
        raise ValueError("Only a single SELECT statement is allowed (no ';').")
    if not _ALLOWED_START.match(cleaned):
        raise ValueError("Only read-only SELECT / WITH queries are allowed.")
    if _FORBIDDEN.search(cleaned):
        raise ValueError("Query contains a forbidden (write/DDL) keyword.")
    if not _LIMIT_PRESENT.search(cleaned):
        cleaned = f"{cleaned}\nLIMIT {_row_cap()}"
    else:
        cleaned = _clamp_limit_in_sql(cleaned)
    return cleaned


def run_readonly_sql(sql: str) -> str:
    """Execute a validated read-only SQL query and return JSON rows.

    Caller is responsible for RBAC (see agent_tools.build_tools, which only
    exposes this to admin / super_admin).
    """
    try:
        safe_sql = _validate_sql(sql)
    except ValueError as exc:
        return _json({"error": str(exc)})

    try:
        rows = run_query(safe_sql)
    except Exception as exc:  # surface DB errors to the agent so it can retry
        _LOG.warning("run_readonly_sql failed: %s", exc)
        return _json({"error": f"SQL execution failed: {exc}"})

    cap = _row_cap()
    truncated = len(rows) > cap
    payload = {
        "sql": safe_sql,
        "row_count": len(rows),
        "truncated": truncated,
        "rows": rows[:cap],
    }
    if len(rows) > cap:
        payload["note"] = f"Showing first {cap} of {len(rows)} rows. Use GROUP BY / aggregates for large result sets."
    from tools.tool_output import cap_json
    return cap_json(payload)
