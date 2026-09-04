from __future__ import annotations

import argparse
import os
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from greeting import (bye_message, classify_smalltalk, greeting_message,
                      help_message, thanks_message)
from main import run_query
from pretty_output import print_tms_response
from session_memory import ChatTurn

_CONSOLE = Console()

MemoryItem = ChatTurn


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Persistent TMS chat CLI")
    p.add_argument(
        "--user-id",
        type=int,
        default=None,
        help="RBAC user id (default: TMS_CLI_USER_ID env or 1)",
    )
    p.add_argument(
        "--role",
        type=str,
        default=None,
        help="RBAC role override (default: from DB or TMS_CLI_USER_ROLE env)",
    )
    p.add_argument(
        "--username",
        type=str,
        default=None,
        help="Resolve user_id + role from this username (optional)",
    )
    p.add_argument(
        "--company-id",
        type=int,
        default=None,
        help="Company ID for chat authorization (default: TMS_CLI_COMPANY_ID env)",
    )
    return p.parse_args()


# --------------------------------------------------------------------------- #
# Startup helpers (health checks, banner, user resolution)
# --------------------------------------------------------------------------- #
def _run_health_checks() -> list[tuple[str, bool, str]]:
    """Return [(component, ok, detail)] for the startup status table."""
    checks: list[tuple[str, bool, str]] = []

    # Database connectivity.
    try:
        from db import run_query

        run_query("SELECT 1")
        from config import get_settings

        s = get_settings()
        checks.append(("Database", True, f"{s.db_host}:{s.db_port}/{s.db_name}"))
    except Exception as exc:
        checks.append(("Database", False, str(exc)[:60]))

    # LLM API: a real 1-token call, not just "a key string is present". The
    # latter reported healthy while every question failed on a spent balance.
    try:
        from agents.agent import llm_health

        ok, detail = llm_health()
        checks.append(("LLM API", ok, detail))
    except Exception as exc:
        checks.append(("LLM API", False, str(exc)[:60]))

    # Config validation (no hard errors).
    try:
        from config import get_settings, validate_settings

        issues = validate_settings(get_settings())
        hard = [i for i in issues if "empty" in i or "out of range" in i]
        checks.append(("Config", not hard, "; ".join(hard) if hard else "valid"))
    except Exception as exc:
        checks.append(("Config", False, str(exc)[:60]))

    return checks


def _resolve_user(username: Optional[str]) -> tuple[int, str, Optional[str], Optional[int], bool]:
    """Map a username -> (user_id, role, full_name, company_id, found_in_db)."""
    if not username:
        return 1, "admin", None, None, False
    try:
        from db import run_query

        rows = run_query(
            "SELECT id, role, full_name, company_id FROM users WHERE username=%s AND active=1 LIMIT 1",
            [username],
        )
        if rows:
            r = rows[0]
            company_id = r.get("company_id")
            return (
                int(r["id"]),
                str(r["role"] or "admin").lower(),
                r.get("full_name"),
                int(company_id) if company_id is not None else None,
                True,
            )
    except Exception:
        pass
    return 1, "admin", None, None, False


def _lookup_user_by_id(
    user_id: int,
    role_override: Optional[str] = None,
) -> tuple[int, str, Optional[str], Optional[int]]:
    """Load user identity from DB by id; fall back to supplied defaults."""
    try:
        from db import run_query

        rows = run_query(
            "SELECT id, role, full_name, company_id FROM users WHERE id=%s AND active=1 LIMIT 1",
            (user_id,),
        )
        if rows:
            r = rows[0]
            company_id = r.get("company_id")
            return (
                int(r["id"]),
                role_override or str(r["role"] or "admin").lower(),
                r.get("full_name"),
                int(company_id) if company_id is not None else None,
            )
    except Exception:
        pass
    return user_id, role_override or "admin", None, None


def _default_cli_user_id() -> int:
    raw = os.getenv("TMS_CLI_USER_ID", "1").strip()
    try:
        return int(raw)
    except ValueError:
        return 1


def _default_cli_company_id() -> Optional[int]:
    raw = os.getenv("TMS_CLI_COMPANY_ID", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _prompt_company_id(default: Optional[int] = None) -> Optional[int]:
    hint = f" [dim](default: {default})[/]" if default is not None else ""
    try:
        raw = _CONSOLE.input(f"[bold]Enter company ID[/]{hint}: ").strip()
        if not raw and default is not None:
            return default
        return int(raw) if raw else None
    except (ValueError, EOFError, KeyboardInterrupt):
        return None


def _ensure_company_access(
    user_id: int,
    company_id: Optional[int],
    user_role: Optional[str] = None,
) -> bool:
    from company_auth import UNAUTHORIZED_MESSAGE, validate_company_chat_access

    authorized, message = validate_company_chat_access(user_id, company_id, user_role)
    if authorized:
        return True
    _CONSOLE.print(f"[red]{message or UNAUTHORIZED_MESSAGE}[/]")
    return False


def _print_banner(
    user_id: int,
    role: str,
    full_name: Optional[str],
    authed: bool,
    company_id: Optional[int] = None,
    company_auth_enabled: bool = False,
) -> None:
    _CONSOLE.print()
    _CONSOLE.print("[bold cyan]Running system health checks...[/]")

    table = Table(title="System Health Status", title_style="italic", border_style="cyan")
    table.add_column("Component", style="bold")
    table.add_column("Status")
    for name, ok, detail in _run_health_checks():
        status = "[green]\u2713 Healthy[/]" if ok else "[red]\u2717 Down[/]"
        table.add_row(name, f"{status}  [dim]{detail}[/]")
    _CONSOLE.print(table)

    tz_name = datetime.now(timezone.utc).astimezone().tzname() or "Local"
    if authed:
        who = full_name or f"user_id={user_id}"
        identity = f"[green]Signed in:[/] {who}  ([dim]role={role}[/])"
        if company_auth_enabled and company_id is not None:
            identity += f"\n[green]Company authorized:[/] company_id={company_id}"
    else:
        identity = "[yellow]\u26a0 Running without user authentication. All devices accessible.[/]"

    if company_auth_enabled and not authed:
        identity = "[red]Company chat authorization is enabled — set TMS_CLI_USER_ID and TMS_CLI_COMPANY_ID in .env or pass --user-id / --company-id.[/]"

    welcome = (
        "[bold]TMS Chatbot (DB + Analytics)[/]\n"
        f"[dim]Timezone: {tz_name}[/]\n"
        f"{identity}\n\n"
        "Type [bold cyan]'quit'[/] or [bold cyan]'exit'[/] to leave.\n"
        "Type [bold cyan]'/reset'[/] to clear session memory.\n"
        "Type [bold cyan]'/health'[/] to re-run system health checks.\n"
        "Type [bold cyan]'/help'[/] to show commands.\n\n"
        "Ask things like: [italic]status of toilets in last 2 hours[/], "
        "[italic]which toilets have low water[/], [italic]list all cleaners[/]."
    )
    _CONSOLE.print(Panel(welcome, title="[bold bright_cyan]Welcome[/]", border_style="bright_blue"))
    _CONSOLE.print()


def run_chat(
    user_id: int,
    role: str,
    full_name: Optional[str],
    authed: bool,
    company_id: Optional[int] = None,
    company_auth_enabled: bool = False,
) -> int:
    _print_banner(user_id, role, full_name, authed, company_id, company_auth_enabled)
    if company_auth_enabled and not authed:
        return 1

    memory: Deque[MemoryItem] = deque(maxlen=15)

    while True:
        try:
            q = _CONSOLE.input("[bold green]User:[/] ")
        except (EOFError, KeyboardInterrupt):
            _CONSOLE.print()
            break

        trimmed = (q or "").strip()
        if not trimmed:
            continue

        low = trimmed.lower()
        if low in {"exit", "quit", "/quit", "/exit"}:
            break
        # "/reset" stays a CLI alias; every other spelling of "clear" is handled
        # by classify_smalltalk below, so the CLI and the HTTP API agree.
        if low == "/reset":
            memory.clear()
            _CONSOLE.print("[dim]Session memory cleared.[/]\n")
            continue
        if low == "/health":
            for name, ok, detail in _run_health_checks():
                mark = "[green]\u2713[/]" if ok else "[red]\u2717[/]"
                _CONSOLE.print(f"  {mark} [bold]{name}[/]: [dim]{detail}[/]")
            _CONSOLE.print()
            continue
        # Slash-prefixed help is the CLI's own command list. Bare "help" is a
        # product question and falls through to help_message() below, which is
        # what a user asking the chatbot for help actually wants.
        if low in {"/help", "/?"}:
            _CONSOLE.print(
                "[dim]Commands:[/] quit | /reset | /health | /help\n"
                "[dim]Otherwise just type your question about TMS data.[/]\n"
            )
            continue

        kind = classify_smalltalk(trimmed)
        if kind is not None:
            if company_auth_enabled and not _ensure_company_access(user_id, company_id, role):
                return 1
            if kind == "reset":
                memory.clear()
                _CONSOLE.print("[dim]Session memory cleared.[/]\n")
                continue
            print_tms_response({
                "help": help_message,
                "greeting": greeting_message,
                "thanks": thanks_message,
                "bye": bye_message,
            }[kind]())
            continue

        if company_auth_enabled and not _ensure_company_access(user_id, company_id, role):
            return 1

        result = run_query(
            trimmed,
            user_id=user_id,
            user_role=role,
            history=list(memory),
        )
        final_answer = result.get("final_answer", "No response generated.")
        print_tms_response(final_answer)
        memory.append((trimmed, final_answer))

    return 0


def main() -> int:
    args = parse_args()
    from config import get_settings

    company_auth_enabled = get_settings().enable_company_chat_auth
    user_company_id: Optional[int] = None

    if args.username is not None:
        user_id, role, full_name, user_company_id, found = _resolve_user(args.username)
        authed = found
        if not found:
            _CONSOLE.print(f"[red]Unknown username '{args.username}'.[/]")
    elif args.user_id is not None:
        user_id, role, full_name, user_company_id = _lookup_user_by_id(
            args.user_id,
            (args.role or os.getenv("TMS_CLI_USER_ROLE") or "").strip().lower() or None,
        )
        authed = True
    else:
        default_uid = _default_cli_user_id()
        default_role = (args.role or os.getenv("TMS_CLI_USER_ROLE") or "").strip().lower() or None
        user_id, role, full_name, user_company_id = _lookup_user_by_id(default_uid, default_role)
        authed = True

    if company_auth_enabled and not authed:
        _CONSOLE.print(
            "[red]Authentication is required when ENABLE_COMPANY_CHAT_AUTH=true.[/]"
        )
        return 1

    company_id = args.company_id if args.company_id is not None else _default_cli_company_id()
    if company_auth_enabled and company_id is None:
        company_id = _prompt_company_id(user_company_id)

    if company_auth_enabled:
        # A database outage must exit cleanly, not with a stack trace: the
        # traceback tells the operator nothing they can act on, and buries the
        # one line that matters.
        try:
            allowed = _ensure_company_access(user_id, company_id, role)
        except Exception as exc:
            _CONSOLE.print(
                f"[red]Cannot start:[/] the database is unreachable ({exc}).\n"
                "[dim]The assistant needs it for every question. Check that MySQL "
                "is running and accepting connections, then try again.[/]"
            )
            return 1
        if not allowed:
            return 1

    try:
        return run_chat(
            user_id=user_id,
            role=role,
            full_name=full_name,
            authed=authed,
            company_id=company_id,
            company_auth_enabled=company_auth_enabled,
        )
    finally:
        # Release the shared MySQL connection cleanly when the chat exits.
        try:
            from db import close_shared_connection

            close_shared_connection()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
