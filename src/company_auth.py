"""Company-based chat authorization.

When ``ENABLE_COMPANY_CHAT_AUTH`` is enabled, every chat request must include a
``company_id`` that matches the authenticated user's company in the database.

Platform admins are exempt from the match: the TMS backend already lets a super
admin select any active tenant (via ``X-Company-Id``) without a company grant, so
requiring one here would lock them out of the chat. ``company_id`` is still
required for them, because query scoping depends on it.
"""
from __future__ import annotations

from typing import Optional, Set, Tuple

from config import ADMIN_ROLES, get_settings
from logging_setup import get_logger

_LOG = get_logger("company_auth")

UNAUTHORIZED_MESSAGE = "You are not authorized to use this chatbot."


def _is_platform_admin(user_id: int, user_role: Optional[str] = None) -> bool:
    """Admin only when the DATABASE says so.

    This previously trusted the caller-supplied role, so a request carrying
    `X-User-Role: super_admin` bypassed the company check entirely. The claim is
    now ignored and the role is read from `users`.
    """
    from db import run_query

    try:
        rows = run_query(
            "SELECT role FROM users WHERE id=%s AND active=1 LIMIT 1", (user_id,)
        )
    except Exception as exc:
        _LOG.warning("platform-admin check failed for user_id=%s: %s", user_id, exc)
        return False
    if not rows:
        return False
    db_role = str(rows[0].get("role") or "").strip().lower()
    if user_role and str(user_role).strip().lower() != db_role:
        _LOG.warning(
            "company auth: ignoring claimed role %r for user_id=%s; database says %r",
            user_role, user_id, db_role,
        )
    return db_role in ADMIN_ROLES


def get_user_company_ids(user_id: int) -> Set[int]:
    """Return all company IDs linked to the user (direct FK + assignments)."""
    from db import run_query

    ids: Set[int] = set()
    rows = run_query(
        "SELECT company_id FROM users WHERE id=%s AND active=1 LIMIT 1",
        (user_id,),
    )
    if rows and rows[0].get("company_id") is not None:
        ids.add(int(rows[0]["company_id"]))

    for row in run_query(
        "SELECT company_id FROM user_company_assignment WHERE user_id=%s",
        (user_id,),
    ):
        if row.get("company_id") is not None:
            ids.add(int(row["company_id"]))
    return ids


def validate_company_chat_access(
    user_id: int,
    company_id: Optional[int],
    user_role: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Return ``(authorized, denial_message)``.

    When authorization is disabled via config, always returns ``(True, None)``.
    """
    if not get_settings().enable_company_chat_auth:
        return True, None

    if company_id is None:
        _LOG.warning("company auth denied user_id=%s reason=missing_company_id", user_id)
        return False, UNAUTHORIZED_MESSAGE

    try:
        requested = int(company_id)
    except (TypeError, ValueError):
        _LOG.warning("company auth denied user_id=%s reason=invalid_company_id", user_id)
        return False, UNAUTHORIZED_MESSAGE

    if _is_platform_admin(user_id, user_role):
        _LOG.info("company auth allowed user_id=%s role=%s requested=%s reason=platform_admin",
                  user_id, user_role, requested)
        return True, None

    try:
        user_companies = get_user_company_ids(user_id)
    except Exception as exc:
        # Fail closed, but say what actually happened. This used to propagate and
        # crash the CLI with a raw traceback; reporting it as "not authorized"
        # would be equally wrong - the user's access is unknown, not denied.
        _LOG.error("company auth could not be checked for user_id=%s: %s", user_id, exc)
        return False, (
            "I cannot verify your access right now because the database is "
            "unreachable. This is not a permissions problem - please try again "
            "once the database is back."
        )

    if not user_companies or requested not in user_companies:
        _LOG.warning(
            "company auth denied user_id=%s requested=%s user_companies=%s",
            user_id,
            requested,
            sorted(user_companies),
        )
        return False, UNAUTHORIZED_MESSAGE

    return True, None
