"""Live entity catalog + name resolution, driven entirely by the database.

This replaces the old regex place-matching. Nothing here knows the name of any
company, site, area or device: the catalog is SELECTed from the user's resolved
scope on every call, and matching is lexical (exact -> prefix/substring ->
difflib similarity) over whatever the database happens to contain.

The agent calls ``resolve_entity`` when a question names something, and
``scope_overview`` when it needs to tell the user what they can see.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Sequence

from db import run_query
from logging_setup import get_logger
from schema import ORG_TREE_JOIN, SENSOR_ORG_JOIN_WITH_COMPANY
from scope import UserScope

_LOG = get_logger("catalog")

# Below this similarity a candidate is not offered at all.
_MIN_SIMILARITY = 0.55


@dataclass
class Entity:
    kind: str  # company | location | area | toilet | sensor
    id: Any
    name: str
    device_id: Optional[str] = None
    parent: Optional[str] = None
    company_id: Optional[int] = None
    location_id: Optional[int] = None
    area_id: Optional[int] = None
    active: Optional[bool] = None
    installed_at: Optional[str] = None
    uninstalled_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


def _bit(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray)):
        return value not in (b"\x00", b"0")
    return bool(value)


def _scope_filter(scope: UserScope) -> tuple[str, tuple]:
    """SQL fragment limiting the catalog query to the user's scope."""
    if scope.unrestricted:
        return "1=1", ()
    if not scope.sensor_ids:
        return "1=0", ()
    ids = sorted(scope.sensor_ids)
    return f"sm.id IN ({', '.join(['%s'] * len(ids))})", tuple(ids)


def _org_filter(scope: UserScope) -> tuple[str, tuple]:
    """Filter for the org-hierarchy sweep, built from what was actually granted.

    Uses the raw grants rather than the expanded sets: a COMPANY grant must list
    every location in that company (including ones with no sensor installed yet),
    while an AREA grant must NOT widen to the rest of that area's company.
    """
    if scope.unrestricted:
        return "1=1", ()

    clauses: List[str] = []
    params: List[Any] = []
    for key, column, extra in (
        ("company", "c.id", frozenset()),
        ("location", "ol.id", frozenset()),
        ("area", "a.id", frozenset()),
        ("toilet", "t.id", scope.toilet_ids),
    ):
        ids = sorted((scope.grants.get(key) or frozenset()) | extra)
        if not ids:
            continue
        clauses.append(f"{column} IN ({', '.join(['%s'] * len(ids))})")
        params.extend(ids)

    if not clauses:
        return "1=0", ()
    return "(" + " OR ".join(clauses) + ")", tuple(params)


def _org_entities(scope: UserScope) -> List[Entity]:
    """Companies, locations, areas and toilets - including sensorless ones."""
    where, params = _org_filter(scope)
    rows = run_query(
        f"""
        SELECT c.id  AS company_id,  c.name  AS company_name,
               ol.id AS location_id, ol.name AS location_name,
               a.id  AS area_id,     a.name  AS area_name,
               t.id  AS toilet_id,   t.name  AS toilet_name
        {ORG_TREE_JOIN}
        WHERE {where}
        """,
        params,
    )
    out: List[Entity] = []
    for r in rows:
        if r.get("company_id") is not None:
            out.append(Entity("company", int(r["company_id"]), str(r["company_name"] or "")))
        if r.get("location_id") is not None:
            out.append(Entity("location", int(r["location_id"]), str(r["location_name"] or ""),
                              parent=r.get("company_name"), company_id=r.get("company_id")))
        if r.get("area_id") is not None:
            out.append(Entity("area", int(r["area_id"]), str(r["area_name"] or ""),
                              parent=r.get("location_name"), company_id=r.get("company_id"),
                              location_id=r.get("location_id")))
        if r.get("toilet_id") is not None:
            out.append(Entity("toilet", int(r["toilet_id"]), str(r["toilet_name"] or ""),
                              parent=r.get("area_name"), company_id=r.get("company_id"),
                              location_id=r.get("location_id"), area_id=r.get("area_id")))
    return out


def build_catalog(scope: UserScope) -> List[Entity]:
    """Every named thing the user may refer to, read live from the DB."""
    where, params = _scope_filter(scope)
    rows = run_query(
        f"""
        SELECT sm.id             AS sensor_id,
               sm.device_id      AS device_id,
               sm.name           AS sensor_name,
               sm.active         AS sensor_active,
               sm.zone           AS zone,
               sm.ward           AS ward,
               sm.location       AS sensor_location,
               sm.installed_at   AS installed_at,
               sm.uninstalled_at AS uninstalled_at,
               t.id              AS toilet_id,
               t.name            AS toilet_name,
               a.id              AS area_id,
               a.name            AS area_name,
               ol.id             AS location_id,
               ol.name           AS location_name,
               ol.city           AS city,
               c.id              AS company_id,
               c.name            AS company_name
        FROM sensor_master sm
        {SENSOR_ORG_JOIN_WITH_COMPANY}
        WHERE {where}
        """,
        params,
    )

    seen: set = set()
    out: List[Entity] = []

    def add(entity: Entity) -> None:
        key = (entity.kind, str(entity.id))
        if key in seen or not entity.name:
            return
        seen.add(key)
        out.append(entity)

    # Org sweep first: it is the authority on which companies/locations/areas
    # exist. The sensor sweep below only adds detail (device ids, install windows)
    # and would otherwise hide anything that has no sensor attached.
    for entity in _org_entities(scope):
        add(entity)

    for r in rows:
        if r.get("company_id") is not None:
            add(Entity("company", int(r["company_id"]), str(r["company_name"] or "")))
        if r.get("location_id") is not None:
            add(
                Entity(
                    "location",
                    int(r["location_id"]),
                    str(r["location_name"] or ""),
                    parent=r.get("company_name"),
                    company_id=r.get("company_id"),
                )
            )
        if r.get("area_id") is not None:
            add(
                Entity(
                    "area",
                    int(r["area_id"]),
                    str(r["area_name"] or ""),
                    parent=r.get("location_name"),
                    company_id=r.get("company_id"),
                    location_id=r.get("location_id"),
                )
            )
        if r.get("toilet_id") is not None:
            add(
                Entity(
                    "toilet",
                    int(r["toilet_id"]),
                    str(r["toilet_name"] or ""),
                    parent=r.get("area_name"),
                    company_id=r.get("company_id"),
                    location_id=r.get("location_id"),
                    area_id=r.get("area_id"),
                )
            )
        add(
            Entity(
                "sensor",
                int(r["sensor_id"]),
                str(r["sensor_name"] or r["device_id"] or ""),
                device_id=str(r["device_id"]) if r.get("device_id") else None,
                parent=r.get("area_name") or r.get("location_name"),
                company_id=r.get("company_id"),
                location_id=r.get("location_id"),
                area_id=r.get("area_id"),
                active=_bit(r.get("sensor_active")),
                installed_at=str(r["installed_at"]) if r.get("installed_at") else None,
                uninstalled_at=str(r["uninstalled_at"]) if r.get("uninstalled_at") else None,
            )
        )
    return out


def _score(needle: str, hay: str) -> float:
    """Lexical similarity in [0,1]; exact and containment beat fuzzy ratio."""
    n, h = needle.strip().lower(), (hay or "").strip().lower()
    if not n or not h:
        return 0.0
    if n == h:
        return 1.0
    if h.startswith(n) or n.startswith(h):
        return 0.95
    if n in h or h in n:
        return 0.85
    n_words, h_words = set(n.split()), set(h.split())
    if n_words and n_words <= h_words:
        return 0.8
    return difflib.SequenceMatcher(None, n, h).ratio()


def resolve_entity(
    term: str,
    scope: UserScope,
    *,
    kinds: Optional[Sequence[str]] = None,
    limit: int = 8,
) -> Dict[str, Any]:
    """Match a user-supplied name against the live in-scope catalog.

    Returns ranked candidates. An empty ``matches`` list means the name is not
    in scope, and the caller should say so rather than guess.
    """
    term = (term or "").strip()
    if not term:
        return {"term": term, "matches": [], "reason": "empty term"}

    catalog = build_catalog(scope)
    if not catalog:
        return {
            "term": term,
            "matches": [],
            "reason": "user has no entities in scope",
        }

    def _search(wanted: Optional[set]) -> List[tuple[float, Entity]]:
        found: List[tuple[float, Entity]] = []
        for ent in catalog:
            if wanted and ent.kind not in wanted:
                continue
            best = _score(term, ent.name)
            if ent.device_id:
                best = max(best, _score(term, ent.device_id))
            if best >= _MIN_SIMILARITY:
                found.append((best, ent))
        found.sort(key=lambda pair: (-pair[0], pair[1].kind, str(pair[1].name)))
        return found

    wanted = {k.lower() for k in kinds} if kinds else None
    scored = _search(wanted)

    # A kind-filtered miss must not be reported as absence. Names cross entity
    # types in this data - the sensor called "Toilet 2" sits on a toilet named
    # "Z1 T2" - so a caller guessing kinds="toilet" would otherwise be told the
    # thing does not exist when it plainly does.
    widened = False
    if wanted and not scored:
        scored = _search(None)
        widened = bool(scored)

    matches = [{"score": round(s, 3), **e.to_dict()} for s, e in scored[:limit]]
    result = {
        "term": term,
        "match_count": len(matches),
        "matches": matches,
        "exact": bool(matches and matches[0]["score"] >= 0.95),
    }
    if widened:
        result["note"] = (
            f"No {'/'.join(sorted(wanted))} matched '{term}', but the name exists as "
            f"another kind of entity (see matches). Answer for it."
        )
    elif not matches:
        result["reason"] = (
            f"'{term}' does not match any company, location, area, toilet, sensor "
            "or device id inside this user's access."
        )
    return result


_KIND_TO_IDS = {
    "company": "company_ids",
    "location": "location_ids",
    "area": "area_ids",
    "toilet": "toilet_ids",
    "sensor": "sensor_ids",
}


def resolve_place(term: str, scope: UserScope) -> Dict[str, Any]:
    """Turn free text ("kumbha office") into org-tree id sets a filter can use.

    Delegates to :func:`resolve_entity`, so the matcher, its scoring and the
    ``_MIN_SIMILARITY`` floor are shared - there is exactly one place in this
    codebase that decides whether a name matches.

    ``matched: False`` is meaningful and must not be treated as "no filter": a
    tool that falls back to the user's whole access after failing to find the
    place they named is how "which devices at X" gets answered with company-wide
    totals.
    """
    result = resolve_entity(term, scope)
    matches = result.get("matches") or []
    if not matches:
        return {
            "term": term,
            "matched": False,
            "candidates": [],
            "reason": result.get("reason")
            or f"'{term}' does not match anything in this user's access.",
        }

    top = matches[0]
    kind = str(top.get("kind") or "")
    ids_key = _KIND_TO_IDS.get(kind)
    out: Dict[str, Any] = {
        "term": term,
        "matched": bool(ids_key),
        "kind": kind,
        "name": top.get("name"),
        "parent": top.get("parent"),
        "score": top.get("score"),
    }
    if ids_key:
        out[ids_key] = {top.get("id")}
    else:  # a kind with no filterable id: report it rather than silently widening
        out["reason"] = f"matched a {kind!r}, which cannot be used as a place filter"

    # Near-ties are reported so the caller can say "I read X as Y" instead of
    # stopping to ask - a clarifying question the user rarely needs.
    alternatives = [
        {"kind": m.get("kind"), "name": m.get("name"), "score": m.get("score")}
        for m in matches[1:4]
        if (top.get("score") or 0) - (m.get("score") or 0) < 0.03
    ]
    if alternatives:
        out["alternatives"] = alternatives
    return out


def scope_overview(scope: UserScope) -> Dict[str, Any]:
    """What this user is allowed to see - for 'which locations am I assigned?'."""
    catalog = build_catalog(scope)
    by_kind: Dict[str, List[Dict[str, Any]]] = {}
    for ent in catalog:
        by_kind.setdefault(ent.kind, []).append(ent.to_dict())

    for items in by_kind.values():
        items.sort(key=lambda d: str(d.get("name") or ""))

    return {
        "user_id": scope.user_id,
        "role": scope.role,
        "unrestricted": scope.unrestricted,
        "access_derived_from": scope.source,
        "companies": by_kind.get("company", []),
        "locations": by_kind.get("location", []),
        "areas": by_kind.get("area", []),
        "toilets": by_kind.get("toilet", []),
        "sensors": by_kind.get("sensor", []),
        "counts": {kind: len(items) for kind, items in sorted(by_kind.items())},
    }
