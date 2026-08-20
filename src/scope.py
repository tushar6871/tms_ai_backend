"""DB-derived RBAC scope resolution.

Everything here is read from the live database - there are no hardcoded user,
company, location or device names. ``resolve_scope`` walks the org hierarchy
(company -> location -> area -> toilet -> sensor) and returns the exact set of
rows a user may see.

Why device *windows* and not plain device ids
---------------------------------------------
``sensor_master.device_id`` is NOT unique: the same physical unit is re-installed
at a different site over time, producing several rows with disjoint
``[installed_at, uninstalled_at)`` intervals under different companies. The fact
tables (``gases_data``, ``cleaner_log``, ``toilet_feedback``) only carry
``device_id`` - ``gases_data.toilet_id`` is NULL for every row - so a reading is
owned by whichever sensor's install window contains its timestamp. Scoping on a
bare device id therefore leaks other tenants' history. Every scope here is a
``(device_id, installed_at, uninstalled_at)`` triple and the SQL guard turns it
into a time-bounded predicate.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from config import get_settings
from db import run_query
from logging_setup import get_logger
from schema import SENSOR_ORG_JOIN

_LOG = get_logger("scope")

# The ONLY role that bypasses scoping. Compared case-insensitively.
#
# "admin" and "superadmin" used to be listed here and match no row in `users`
# (the real roles are SUPER_ADMIN / COMPANY_ADMIN / SUB_ADMIN / USER / CLEANER).
# They only ever arrived from a caller-supplied string or a fail-open default,
# so listing them handed unrestricted access to unauthenticated callers.
UNRESTRICTED_ROLES = frozenset({"super_admin"})

# Roles allowed to fall back to their whole company when no explicit grant rows
# exist. Anything else with no grants resolves to an empty (deny-all) scope.
COMPANY_WIDE_ROLES = frozenset({"company_admin", "sub_admin"})


@dataclass(frozen=True)
class DeviceWindow:
    """One sensor installation: a device id bounded by its install interval."""

    device_id: str
    sensor_id: int
    toilet_id: Optional[int] = None
    company_id: Optional[int] = None
    location_id: Optional[int] = None
    area_id: Optional[int] = None
    installed_at: Optional[datetime] = None
    uninstalled_at: Optional[datetime] = None
    name: Optional[str] = None
    active: bool = True


@dataclass(frozen=True)
class UserScope:
    """Everything a user is permitted to see, resolved from the database."""

    user_id: int
    role: str
    unrestricted: bool = False
    company_ids: FrozenSet[int] = field(default_factory=frozenset)
    location_ids: FrozenSet[int] = field(default_factory=frozenset)
    area_ids: FrozenSet[int] = field(default_factory=frozenset)
    toilet_ids: FrozenSet[int] = field(default_factory=frozenset)
    sensor_ids: FrozenSet[int] = field(default_factory=frozenset)
    windows: Tuple[DeviceWindow, ...] = ()
    source: str = "none"
    # What was actually granted, before expansion. The catalog needs this to list
    # entities that own no sensor yet (a new site, an empty area): those cannot be
    # reached by expanding grants into sensor installations.
    grants: Dict[str, FrozenSet[int]] = field(default_factory=dict)

    @property
    def device_ids(self) -> List[str]:
        """Distinct device ids, order-stable. For the legacy curated tools."""
        seen: Dict[str, None] = {}
        for w in self.windows:
            seen.setdefault(w.device_id, None)
        return list(seen)

    @property
    def is_empty(self) -> bool:
        return not self.unrestricted and not self.windows

    def describe(self) -> str:
        if self.unrestricted:
            return "unrestricted (all companies)"
        return (
            f"companies={sorted(self.company_ids)} locations={sorted(self.location_ids)} "
            f"areas={sorted(self.area_ids)} installs={len(self.windows)} via={self.source}"
        )


def _fetch_user_row(user_id: int) -> Optional[Dict[str, Any]]:
    rows = run_query(
        "SELECT id, username, full_name, role, company_id FROM users "
        "WHERE id=%s AND active=1 LIMIT 1",
        (user_id,),
    )
    return rows[0] if rows else None


def _fetch_grants(user_id: int) -> Dict[str, set]:
    """Collect explicit grants from the modern and legacy assignment tables."""
    grants: Dict[str, set] = {
        "company": set(),
        "location": set(),
        "area": set(),
        "toilet": set(),
        "sensor": set(),
    }

    # Modern generic table: scope_type in (COMPANY, LOCATION, AREA, TOILET).
    try:
        for r in run_query(
            "SELECT scope_type, scope_ref_id, company_id FROM user_scope_assignment "
            "WHERE user_id=%s",
            (user_id,),
        ):
            kind = str(r.get("scope_type") or "").strip().lower()
            ref = r.get("scope_ref_id")
            if kind in grants and ref is not None:
                grants[kind].add(int(ref))
    except Exception as exc:  # table absent on older deployments
        _LOG.debug("user_scope_assignment unavailable: %s", exc)

    # Legacy per-entity tables kept in sync by the main app.
    for sql, key, col in (
        (
            "SELECT company_id FROM user_company_assignment WHERE user_id=%s",
            "company",
            "company_id",
        ),
        (
            "SELECT location_id FROM user_location_assignment WHERE user_id=%s",
            "location",
            "location_id",
        ),
        (
            "SELECT sensor_id, toilet_id FROM user_sensor_assignment WHERE user_id=%s",
            "sensor",
            "sensor_id",
        ),
    ):
        try:
            rows = run_query(sql, (user_id,))
        except Exception as exc:
            _LOG.debug("%s grants unavailable: %s", key, exc)
            continue
        for r in rows:
            v = r.get(col)
            if v is not None:
                grants[key].add(int(v))
            if key == "sensor" and r.get("toilet_id") is not None:
                grants["toilet"].add(int(r["toilet_id"]))

    return grants


_WINDOW_SELECT = """
    SELECT sm.id             AS sensor_id,
           sm.device_id      AS device_id,
           sm.name           AS name,
           sm.active         AS active,
           sm.installed_at   AS installed_at,
           sm.uninstalled_at AS uninstalled_at,
           sm.toilet_id      AS toilet_id,
           a.id              AS area_id,
           ol.id             AS location_id,
           ol.company_id     AS company_id
    FROM sensor_master sm
""" + SENSOR_ORG_JOIN + """
    WHERE sm.device_id IS NOT NULL AND sm.device_id <> ''
"""


def _truthy_bit(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray)):
        return value not in (b"\x00", b"0")
    return bool(value)


def _rows_to_windows(rows: Sequence[Dict[str, Any]]) -> Tuple[DeviceWindow, ...]:
    out: List[DeviceWindow] = []
    for r in rows:
        out.append(
            DeviceWindow(
                device_id=str(r["device_id"]),
                sensor_id=int(r["sensor_id"]),
                toilet_id=int(r["toilet_id"]) if r.get("toilet_id") is not None else None,
                company_id=int(r["company_id"]) if r.get("company_id") is not None else None,
                location_id=int(r["location_id"]) if r.get("location_id") is not None else None,
                area_id=int(r["area_id"]) if r.get("area_id") is not None else None,
                installed_at=r.get("installed_at"),
                uninstalled_at=r.get("uninstalled_at"),
                name=r.get("name"),
                active=_truthy_bit(r.get("active")),
            )
        )
    return tuple(out)


def _expand_windows(grants: Dict[str, set]) -> Tuple[DeviceWindow, ...]:
    """Turn hierarchy grants into concrete sensor installations."""
    clauses: List[str] = []
    params: List[Any] = []
    for key, column in (
        ("company", "ol.company_id"),
        ("location", "ol.id"),
        ("area", "a.id"),
        ("toilet", "sm.toilet_id"),
        ("sensor", "sm.id"),
    ):
        ids = sorted(grants.get(key) or ())
        if not ids:
            continue
        clauses.append(f"{column} IN ({', '.join(['%s'] * len(ids))})")
        params.extend(ids)

    if not clauses:
        return ()

    sql = f"{_WINDOW_SELECT} AND ({' OR '.join(clauses)})"
    return _rows_to_windows(run_query(sql, tuple(params)))


def _resolve_scope_uncached(user_id: int, user_role: str) -> UserScope:
    requested = str(user_role or "").strip().lower()
    user_row = _fetch_user_row(user_id) if user_id and user_id > 0 else None

    # Existence is checked FIRST and fails closed. This ordering is load-bearing:
    # when the role test ran first, a caller-supplied "admin" granted unrestricted
    # access to a user id that does not exist (or to id 0 / -1).
    if not user_row:
        _LOG.warning(
            "scope: user_id=%s not found or inactive (claimed role=%r) -> deny all",
            user_id, requested,
        )
        return UserScope(user_id=user_id, role=requested, source="unknown_user")

    # The database is the sole authority on role; a caller's claim is never used.
    role_l = str(user_row.get("role") or "").strip().lower()
    if requested and requested != role_l:
        _LOG.warning(
            "scope: ignoring caller-supplied role %r for user_id=%s; database says %r",
            requested, user_id, role_l,
        )

    if role_l in UNRESTRICTED_ROLES:
        return UserScope(
            user_id=user_id,
            role=role_l,
            unrestricted=True,
            source="unrestricted_role",
        )

    grants = _fetch_grants(user_id)
    source = "explicit_grants"

    # Company-level roles fall back to their own company when nothing explicit
    # has been assigned. Any other role with no grants stays empty (deny-all).
    if not any(grants.values()):
        home_company = user_row.get("company_id")
        if role_l in COMPANY_WIDE_ROLES and home_company is not None:
            grants["company"].add(int(home_company))
            source = "home_company_fallback"
        else:
            _LOG.info("scope: user_id=%s role=%s has no grants -> deny all", user_id, role_l)
            return UserScope(user_id=user_id, role=role_l, source="no_grants")

    windows = _expand_windows(grants)

    scope = UserScope(
        user_id=user_id,
        role=role_l,
        unrestricted=False,
        company_ids=frozenset(w.company_id for w in windows if w.company_id is not None)
        | frozenset(int(c) for c in grants["company"]),
        location_ids=frozenset(w.location_id for w in windows if w.location_id is not None)
        | frozenset(int(c) for c in grants["location"]),
        area_ids=frozenset(w.area_id for w in windows if w.area_id is not None)
        | frozenset(int(c) for c in grants["area"]),
        toilet_ids=frozenset(w.toilet_id for w in windows if w.toilet_id is not None),
        sensor_ids=frozenset(w.sensor_id for w in windows),
        windows=windows,
        source=source,
        grants={k: frozenset(int(v) for v in vals) for k, vals in grants.items() if vals},
    )
    _LOG.info("scope resolved user_id=%s role=%s %s", user_id, role_l, scope.describe())
    return scope


class _ScopeMemo:
    """In-process TTL memo for UserScope objects (not JSON-serialisable)."""

    def __init__(self) -> None:
        self._data: Dict[Tuple[int, str], Tuple[float, UserScope]] = {}

    def get_or_build(self, user_id: int, role: str, ttl: int) -> UserScope:
        key = (user_id, role.lower())
        now = time.monotonic()
        hit = self._data.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        scope = _resolve_scope_uncached(user_id, role)
        self._data[key] = (now, scope)
        return scope

    def clear(self) -> None:
        self._data.clear()


_SCOPE_MEMO = _ScopeMemo()


def resolve_scope(user_id: int, user_role: str = "") -> UserScope:
    """Resolve (and briefly cache) a user's data scope from the database."""
    ttl = get_settings().tms_query_cache_ttl_sec
    if ttl <= 0:
        return _resolve_scope_uncached(user_id, user_role)
    return _SCOPE_MEMO.get_or_build(user_id, str(user_role or ""), ttl)


def clear_scope_cache() -> None:
    _SCOPE_MEMO.clear()


def all_shared_device_ids() -> List[str]:
    """Device ids registered more than once anywhere in the fleet.

    The scoped variant below reads ``scope.windows``, which an unrestricted
    platform admin does not have - so admins, the one audience that sees every
    duplicate at once, were told nothing about them and listed the same MAC under
    two companies as if they were unrelated rows.
    """
    rows = run_query(
        """
        SELECT device_id
        FROM sensor_master
        GROUP BY device_id
        HAVING COUNT(*) > 1
        ORDER BY device_id
        """
    )
    return [str(r["device_id"]) for r in rows]


def shared_device_ids(scope: UserScope) -> List[str]:
    """Scoped device ids that another tenant also uses in a different interval.

    A bare device-id question about one of these is ambiguous without a time
    bound, so the agent is told to say which installation it answered for.
    """
    if not scope.windows:
        return []
    ids = sorted({w.device_id for w in scope.windows})
    placeholders = ", ".join(["%s"] * len(ids))
    rows = run_query(
        f"""
        SELECT device_id
        FROM sensor_master
        WHERE device_id IN ({placeholders})
        GROUP BY device_id
        HAVING COUNT(*) > 1
        """,
        tuple(ids),
    )
    return [str(r["device_id"]) for r in rows]
