"""AST-level guard that makes model-written SQL safe for any role.

The model is free to write whatever SELECT it likes. Before execution the
statement is parsed with sqlglot and rewritten so that every physical table is
replaced by a scoped sub-select:

    FROM gases_data gd
    ->
    FROM (SELECT * FROM gases_data
          WHERE (device_id = 'AA:..' AND created_at >= '2026-07-05'
                                     AND created_at <  '2026-07-21')
             OR (device_id = 'BB:..' AND created_at >= '2026-07-03')) AS gd

Because the filter is injected into the AST rather than appended as text, the
model cannot bypass it with a UNION, a sub-select, a CTE or a comment. A query
referencing a table with no scope path (or a blocked one) is rejected outright.

The DB account is already ``GRANT SELECT`` only, so this layer exists to stop
*cross-tenant reads*, not writes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp

import schema
from config import get_settings
from logging_setup import get_logger
from scope import UserScope

_LOG = get_logger("sql_guard")

_DIALECT = "mysql"


class SqlNotAllowed(ValueError):
    """Raised when a statement cannot be made safe."""


# All schema knowledge lives in schema.py - this module only applies it.
BLOCKED_TABLES = schema.BLOCKED_TABLES
_SENSITIVE_COLUMNS = schema.SENSITIVE_COLUMNS
_DEVICE_TIME_TABLES = schema.DEVICE_TIME_TABLES
_ID_TABLES = schema.ID_TABLES
_INDIRECT_TABLES = schema.INDIRECT_TABLES


def _quote(value: str) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def _ts(value: datetime) -> str:
    if isinstance(value, datetime):
        return _quote(value.strftime("%Y-%m-%d %H:%M:%S"))
    return _quote(str(value))


def _id_list(values) -> str:
    ints = sorted({int(v) for v in values})
    return ", ".join(str(v) for v in ints) if ints else "NULL"


def _device_time_predicate(scope: UserScope, time_col: str) -> str:
    """OR-ed (device, install-interval) pairs -- the tenant boundary for facts."""
    parts: List[str] = []
    for w in scope.windows:
        conds = [f"device_id = {_quote(w.device_id)}"]
        if w.installed_at is not None:
            conds.append(f"{time_col} >= {_ts(w.installed_at)}")
        if w.uninstalled_at is not None:
            conds.append(f"{time_col} < {_ts(w.uninstalled_at)}")
        parts.append("(" + " AND ".join(conds) + ")")
    if not parts:
        return "1 = 0"
    return " OR ".join(parts)


def _toilet_grant_predicate(scope: UserScope) -> str:
    """OR-ed org conditions selecting the toilets this user was granted.

    Reads the RAW grants, mirroring ``scope._expand_windows``, so a company grant
    still covers a toilet that has no sensor installed yet - and an area grant
    does not widen to the whole tenant.
    """
    grants = getattr(scope, "grants", None) or {}
    parts: List[str] = []
    for key, column in (("company", "ol2.company_id"), ("location", "ol2.id"),
                        ("area", "a2.id"), ("toilet", "t2.id")):
        ids = grants.get(key) or ()
        if ids:
            parts.append(f"{column} IN ({_id_list(ids)})")
    # Fail closed: no grants must mean no rows, never "no filter".
    return " OR ".join(parts) if parts else "1 = 0"


def _scope_predicate(table: str, scope: UserScope) -> Optional[str]:
    """Return the WHERE fragment restricting ``table`` to ``scope``."""
    if table in _DEVICE_TIME_TABLES:
        return _device_time_predicate(scope, _DEVICE_TIME_TABLES[table])

    if table in _ID_TABLES:
        column, attr = _ID_TABLES[table]
        return f"{column} IN ({_id_list(getattr(scope, attr))})"

    if table in _INDIRECT_TABLES:
        column, template = _INDIRECT_TABLES[table]
        inner = template.format(
            device_time=_device_time_predicate(scope, "in_time"),
            company_ids=_id_list(scope.company_ids),
            sensor_ids=_id_list(scope.sensor_ids),
            toilet_grants=_toilet_grant_predicate(scope),
        )
        return f"{column} IN ({inner})"

    return None


def _projection_for(table: str) -> str:
    """Column list for the scoped sub-select, minus sensitive columns."""
    sensitive = _SENSITIVE_COLUMNS.get(table)
    if not sensitive:
        return "*"
    cols = [c for c in schema.table_columns(table) if c not in sensitive]
    return ", ".join(cols) if cols else "*"


def _collect_cte_names(tree: exp.Expression) -> set:
    names = set()
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            names.add(alias.lower())
    return names


def _assert_read_only(tree: exp.Expression) -> None:
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery, exp.With)):
        raise SqlNotAllowed("Only SELECT / WITH queries are allowed.")

    forbidden = (
        exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Alter, exp.Create,
        exp.Command, exp.Grant if hasattr(exp, "Grant") else exp.Command,
    )
    for node in tree.find_all(*{f for f in forbidden}):
        raise SqlNotAllowed(f"Statement type {type(node).__name__} is not allowed.")

    banned_funcs = {"load_file", "sleep", "benchmark", "user", "version", "database"}
    for fn in tree.find_all(exp.Anonymous):
        name = str(fn.this or "").lower()
        if name in banned_funcs:
            raise SqlNotAllowed(f"Function {name}() is not allowed.")

    if tree.find(exp.Into):
        raise SqlNotAllowed("INTO / OUTFILE is not allowed.")


def _enforce_limit(tree: exp.Expression, cap: int) -> exp.Expression:
    target = tree
    if isinstance(target, (exp.Select, exp.Union)):
        limit = target.args.get("limit")
        if limit is None:
            return target.limit(cap)
        try:
            current = int(limit.expression.this)
        except (AttributeError, TypeError, ValueError):
            return target.limit(cap)
        if current > cap:
            return target.limit(cap)
    return target


def guard_sql(sql: str, scope: UserScope) -> str:
    """Validate and rewrite ``sql`` so it can only read rows inside ``scope``.

    Raises ``SqlNotAllowed`` when the statement cannot be made safe.
    """
    if not sql or not sql.strip():
        raise SqlNotAllowed("Empty SQL.")

    try:
        statements = sqlglot.parse(sql, read=_DIALECT)
    except Exception as exc:
        raise SqlNotAllowed(f"Could not parse SQL: {exc}") from exc

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise SqlNotAllowed("Exactly one statement is allowed.")

    tree = statements[0]
    _assert_read_only(tree)

    cte_names = _collect_cte_names(tree)

    for node in list(tree.find_all(exp.Table)):
        name = (node.name or "").lower()
        if not name or name in cte_names:
            continue  # CTE reference, not a physical table

        if name in BLOCKED_TABLES:
            raise SqlNotAllowed(f"Table {name} is not readable through this assistant.")

        # Admins read everything, but sensitive columns stay hidden.
        if scope.unrestricted and name not in _SENSITIVE_COLUMNS:
            continue

        if scope.unrestricted:
            predicate = None
        else:
            predicate = _scope_predicate(name, scope)
            if predicate is None:
                raise SqlNotAllowed(
                    f"Table {name} has no tenant boundary and cannot be queried "
                    "by a scoped user."
                )

        projection = _projection_for(name)
        where = f" WHERE {predicate}" if predicate else ""
        inner_sql = f"SELECT {projection} FROM {name}{where}"
        try:
            inner = sqlglot.parse_one(inner_sql, read=_DIALECT)
        except Exception as exc:  # pragma: no cover - predicate is generated
            raise SqlNotAllowed(f"Failed to build scope filter: {exc}") from exc

        alias = node.alias_or_name or name
        node.replace(
            exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias)))
        )

    cap = get_settings().tms_sql_row_cap
    tree = _enforce_limit(tree, cap)

    out = tree.sql(dialect=_DIALECT)
    _LOG.debug("guarded sql: %s", out[:400])
    return out
