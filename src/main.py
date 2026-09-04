from __future__ import annotations

import sys
import time
from typing import Any, Dict

_APP = None
_STARTUP_DONE = False

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    raw_args = sys.argv[1:]
    query_args = [a for a in raw_args if not a.startswith("--user-id=") and not a.startswith("--role=")]
    query = " ".join(query_args).strip() or "status of tms per toilet"
    user_id = 1
    user_role = "admin"
    for arg in raw_args:
        if arg.startswith("--user-id="):
            try:
                user_id = int(arg.split("=", 1)[1])
            except ValueError:
                pass
        if arg.startswith("--role="):
            user_role = arg.split("=", 1)[1].strip() or "admin"

    # Instant reply for bare greetings — avoids loading LangGraph / DB stack (~1–2s startup)
    from greeting import (bye_message, classify_smalltalk, greeting_message,
                          help_message, reset_message, thanks_message)
    from pretty_output import print_tms_response

    kind = classify_smalltalk(query)
    if kind is not None:
        print_tms_response({
            "help": help_message,
            "greeting": greeting_message,
            "thanks": thanks_message,
            "bye": bye_message,
            # A one-shot invocation keeps no memory, so there is nothing to clear.
            "reset": lambda: "Nothing to clear in a one-shot command.",
        }[kind]())
        return 0

    result = run_query(query, user_id=user_id, user_role=user_role)
    print_tms_response(result.get("final_answer", "No response generated."))
    return 0


def _ensure_startup() -> None:
    """Runs config validation + logging setup exactly once per process."""
    global _STARTUP_DONE
    if _STARTUP_DONE:
        return
    from logging_setup import get_logger
    from config import ensure_valid_settings, ConfigError

    log = get_logger()
    try:
        ensure_valid_settings()
    except ConfigError as exc:
        log.error("%s", exc)
        # Don't crash the chat; downstream DB calls will surface clearer errors.

    # Warn once if schema.py no longer describes the live database. Logged rather
    # than raised so a schema change degrades loudly instead of taking chat down.
    try:
        from schema import log_validation

        log_validation()
    except Exception as exc:
        log.debug("schema validation skipped: %s", exc)

    _STARTUP_DONE = True


def _get_app():
    global _APP
    if _APP is None:
        _ensure_startup()
        from graph import build_graph

        _APP = build_graph()
    return _APP


def run_query(
    query: str,
    user_id: int = 1,
    user_role: str = "admin",
    history: list[tuple[str, str]] | None = None,
) -> Dict[str, Any]:
    from logging_setup import get_logger

    log = get_logger("query")
    app = _get_app()
    start = time.perf_counter()
    log.info("query start user_id=%s role=%s q=%r", user_id, user_role, query[:120])
    try:
        result = app.invoke(
            {
                "user_query": query,
                "user_id": user_id,
                "user_role": user_role,
                "history": list(history or []),
            }
        )
        log.info("query done ms=%.1f", (time.perf_counter() - start) * 1000.0)
        return result
    except Exception as exc:
        log.exception("query failed ms=%.1f err=%s", (time.perf_counter() - start) * 1000.0, exc)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
