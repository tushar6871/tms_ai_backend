"""Flask HTTP API for the TMS agent.

Endpoints
---------
GET  /health             -> liveness probe (always ok:true while serving)
GET  /health/ready       -> readiness; 503 while running degraded
POST /tmschat            -> run a single query through the agent
POST /tmschat/authorize  -> validate company_id for the caller
POST /tmschat/reset      -> clear the caller's own session memory

Request body (POST /tmschat)
    { "query": "...", "company_id": 10, "session_id": "optional-uuid" }

Caller context comes from headers set by the TMS frontend:
    X-User-Id    (required when ENABLE_COMPANY_CHAT_AUTH=true)
    X-User-Role  (advisory ONLY - the role is re-read from the database)

Conversation memory lives in Redis when REDIS_URL is set, otherwise in-process.
Only the Redis backend is safe with more than one gunicorn worker.

A request that carries no `session_id` is answered with memory switched OFF: the
store cannot key it, so nothing is read and nothing is written. That is a silent
degradation by construction, and it is indistinguishable from a working
integration whose assistant simply forgets everything - so every answer reports
`memory: "enabled"|"disabled"`, the running count of stateless requests is on
/health, and TMS_REQUIRE_SESSION_ID=1 turns it into a 400 instead.

SECURITY NOTE
-------------
There is deliberately no authentication on this API yet: `X-User-Id` is taken at
face value, so anyone who can reach the port can act as any user. Keep it on a
private network, behind the TMS backend. What IS enforced:

  * the role always comes from the database, so a caller cannot claim privilege,
    and an unknown user id resolves to an empty scope rather than to admin;
  * conversation memory is keyed to the caller's user id, so one caller cannot
    read or clear another's history by guessing a session id;
  * per-caller rate limiting, a request size cap, and generic error bodies.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from collections import defaultdict, deque
from threading import Lock
from typing import Deque, Dict, List, NamedTuple, Union

from flask import Flask, Response, g, jsonify, request
from flask_cors import CORS

from company_auth import UNAUTHORIZED_MESSAGE, validate_company_chat_access
from config import get_settings
from greeting import (bye_message, classify_smalltalk, greeting_message,
                      help_message, reset_message, thanks_message)
from logging_setup import get_logger
from main import run_query
from sessions import build_session_store

_LOG = get_logger("api")


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(os.getenv(name, str(default))), hi))
    except ValueError:
        return default


SESSIONS = build_session_store(
    max_turns=_int_env("TMS_SESSION_MAX_TURNS", 15, 1, 100),
    max_sessions=_int_env("TMS_MAX_SESSIONS", 1000, 10, 100_000),
    ttl_sec=_int_env("TMS_SESSION_TTL_SEC", 3600, 60, 86_400),
    redis_url=get_settings().redis_url,
)

# Running several workers over an in-process store splits one conversation across
# them, so history appears and disappears depending on which worker answers.
_WORKERS = _int_env("WEB_CONCURRENCY", 1, 1, 64)

# Conditions the service runs under but should not. It still serves traffic, so
# /health stays ok:true for the liveness probe - but a log line at startup is
# not where anyone looks when users report that the assistant keeps forgetting
# the conversation, so the state is reported on the endpoint too.
def degraded_conditions(workers: int, sessions_shared: bool) -> List[str]:
    """Misconfigurations the service survives but should not run under."""
    out: List[str] = []
    if workers > 1 and not sessions_shared:
        out.append(
            f"session_history_not_shared: WEB_CONCURRENCY={workers} with an "
            "in-process session store. Follow-up questions lose the conversation "
            "at random, depending on which worker answers. Set a reachable "
            "REDIS_URL, or run one worker and scale with GUNICORN_THREADS."
        )
    return out


# Seconds between "no session_id" warnings. This used to be a once-per-process
# flag, so the second and every later occurrence was silent: 124 of 218 logged
# requests arrived without a session id and not one of them produced a warning.
STATELESS_WARN_INTERVAL_SEC = _int_env("TMS_STATELESS_WARN_INTERVAL_SEC", 60, 1, 3600)

# Opt-in strict mode: refuse a request that carries no session_id rather than
# answering it without memory. OFF by default - switching it on is a breaking
# change for any caller that never sends one.
REQUIRE_SESSION_ID = os.getenv("TMS_REQUIRE_SESSION_ID", "0").strip().lower() in {
    "1", "true", "yes", "on"
}

_STATELESS_LOCK = Lock()
_STATELESS_COUNT = 0
_STATELESS_LAST_WARN = 0.0


def _note_stateless(session_id: str, rid: str, endpoint: str) -> bool:
    """Record a request that gets no conversation memory. True when memory is off.

    history() returns [] and append() is a no-op when session_id is empty, both
    silently. A frontend that never sends one therefore looks exactly like a
    working integration whose assistant simply cannot remember anything, which
    is how "it keeps asking me which location" reached us as a model complaint.

    Warnings are rate limited rather than emitted once per process, and the
    running count is exposed on /health, because a single startup-time log line
    is not where anyone looks when users report that the bot forgets everything.
    """
    if session_id:
        return False

    global _STATELESS_COUNT, _STATELESS_LAST_WARN
    now = time.monotonic()
    with _STATELESS_LOCK:
        _STATELESS_COUNT += 1
        count = _STATELESS_COUNT
        due = now - _STATELESS_LAST_WARN >= STATELESS_WARN_INTERVAL_SEC
        if due:
            _STATELESS_LAST_WARN = now
    if due:
        _LOG.warning(
            "request rid=%s to %s carried no session_id: conversation memory is "
            "DISABLED for it (%d such requests so far). Follow-up questions cannot "
            "resolve 'this'/'those'/'what about the others'. Send a stable "
            "session_id per conversation.", rid, endpoint, count,
        )
    return True


def stateless_stats() -> dict:
    """How much traffic is being answered with memory switched off."""
    with _STATELESS_LOCK:
        return {"requests_without_session_id": _STATELESS_COUNT,
                "require_session_id": REQUIRE_SESSION_ID}


# The response body carries this so the frontend can see the problem in DevTools
# without anyone reading a server log.
_NO_MEMORY_WARNING = (
    "no session_id was sent, so this answer was produced without conversation "
    "memory: follow-up questions cannot refer back to it"
)


def _session_required_response(session_id: str, rid: str):
    """400 in strict mode when no session_id was sent; otherwise None."""
    if session_id or not REQUIRE_SESSION_ID:
        return None
    return jsonify({
        "error": "session_id_required",
        "message": "A 'session_id' is required so the assistant can follow the "
                   "conversation. Send one stable id per conversation.",
        "request_id": rid,
    }), 400


DEGRADED: List[str] = degraded_conditions(
    _WORKERS, bool(getattr(SESSIONS, "shared_across_workers", False))
)
for _condition in DEGRADED:
    _LOG.error("running degraded: %s", _condition)

# The agent cannot use a multi-megabyte question anyway, and an uncapped body is
# free memory pressure.
MAX_CONTENT_LENGTH = _int_env("TMS_MAX_REQUEST_BYTES", 64 * 1024, 1024, 10 * 1024 * 1024)
MAX_QUERY_CHARS = _int_env("TMS_MAX_QUERY_CHARS", 8000, 100, 100_000)

# Per-caller rate limit. Client bursts turn into upstream OpenAI 429s, so shed early.
RATE_LIMIT_REQUESTS = _int_env("TMS_RATE_LIMIT_REQUESTS", 20, 1, 10_000)
RATE_LIMIT_WINDOW_SEC = _int_env("TMS_RATE_LIMIT_WINDOW_SEC", 60, 1, 3600)

_RATE: Dict[str, Deque[float]] = defaultdict(deque)
_RATE_LOCK = Lock()


class ResolvedUser(NamedTuple):
    user_id: int
    role: str


def _rate_limited(key: str) -> bool:
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE[key]
        while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SEC:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_REQUESTS:
            return True
        bucket.append(now)
        if len(_RATE) > 10_000:  # keep the map from growing without bound
            for k in [k for k, v in _RATE.items() if not v][:5000]:
                _RATE.pop(k, None)
        return False


def _parse_company_id(payload: dict) -> int | None:
    raw = payload.get("company_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _lookup_user_role(user_id: int) -> str:
    """Role from the database, or "" when unknown.

    Never defaults to a privileged role: this used to return "admin" on a DB miss
    or error, which combined with the old UNRESTRICTED_ROLES to grant a
    nonexistent user unrestricted access to every tenant.
    """
    try:
        from db import run_query

        rows = run_query(
            "SELECT role FROM users WHERE id=%s AND active=1 LIMIT 1",
            (user_id,),
        )
        if rows and rows[0].get("role"):
            return str(rows[0]["role"]).strip().lower()
    except Exception as exc:
        _LOG.warning("role lookup failed for user_id=%s: %s", user_id, exc)
    return ""


def _resolve_request_user() -> Union[ResolvedUser, tuple]:
    """Read the caller from headers. The role always comes from the database."""
    raw_user_id = request.headers.get("X-User-Id")

    if raw_user_id is not None and str(raw_user_id).strip():
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            return jsonify({"error": "invalid_user_id",
                            "message": "X-User-Id must be an integer"}), 400
        # X-User-Role is accepted for logging only. Authorization and scope both
        # re-resolve the role from the database (scope.resolve_scope and
        # company_auth.validate_company_chat_access).
        return ResolvedUser(user_id, _lookup_user_role(user_id))

    if get_settings().enable_company_chat_auth:
        return jsonify({"error": "authentication_required",
                        "message": "X-User-Id header is required"}), 401

    return ResolvedUser(1, _lookup_user_role(1))


def _company_auth_response(user_id: int, company_id: int | None, user_role: str | None = None):
    authorized, message = validate_company_chat_access(user_id, company_id, user_role)
    if authorized:
        return None
    return jsonify({"authorized": False,
                    "answer": message or UNAUTHORIZED_MESSAGE,
                    "error": "company_auth_denied"}), 403


def _cors_origins():
    raw = os.getenv("TMS_CORS_ORIGINS", "").strip()
    if not raw or raw == "*":
        return "*"
    return [o.strip() for o in raw.split(",") if o.strip()]


# --------------------------------------------------------------------------- #
# Flask app
# --------------------------------------------------------------------------- #
def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    origins = _cors_origins()
    if origins == "*":
        _LOG.warning(
            "CORS is open to all origins; set TMS_CORS_ORIGINS to a comma-separated "
            "allow-list before exposing this service"
        )
    CORS(app, resources={r"/*": {"origins": origins}})

    @app.before_request
    def _assign_request_id():
        g.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]

    @app.after_request
    def _echo_request_id(resp):
        rid = getattr(g, "request_id", None)
        if rid:
            resp.headers["X-Request-Id"] = rid
        return resp

    @app.get("/health")
    def health():
        # ok reflects liveness only; `degraded` is how a misconfiguration that
        # still serves traffic becomes visible.
        return jsonify({"ok": True, "service": "tms-agent-api",
                        "sessions": SESSIONS.stats(),
                        "memory": stateless_stats(),
                        "degraded": DEGRADED})

    @app.get("/health/ready")
    def ready():
        """Readiness, as opposed to the liveness /health reports.

        /health must keep saying ok:true - restarting the process does not fix a
        configuration fault, it just brings the same one back. But a monitor that
        only checks ok never sees `degraded`, which is how a split session store
        stayed in production while users reported that the assistant kept asking
        which location they meant. This endpoint fails on that condition.
        """
        healthy = not DEGRADED
        return jsonify({"ok": healthy, "service": "tms-agent-api",
                        "sessions": SESSIONS.stats(),
                        "memory": stateless_stats(),
                        "degraded": DEGRADED}), (200 if healthy else 503)

    @app.post("/tmschat")
    def chat():
        rid = getattr(g, "request_id", "-")
        payload = request.get_json(silent=True) or {}
        query = str(payload.get("query") or payload.get("message") or "").strip()
        if not query:
            return jsonify({"error": "'query' is required", "request_id": rid}), 400
        if len(query) > MAX_QUERY_CHARS:
            return jsonify({
                "error": "query_too_long",
                "message": f"Question exceeds {MAX_QUERY_CHARS} characters.",
                "request_id": rid,
            }), 413

        user_ctx = _resolve_request_user()
        if not isinstance(user_ctx, ResolvedUser):
            return user_ctx
        user_id, user_role = user_ctx.user_id, user_ctx.role

        if _rate_limited(f"user:{user_id}"):
            _LOG.warning("rate limited rid=%s user_id=%s", rid, user_id)
            return jsonify({
                "error": "rate_limited",
                "answer": "You are sending requests faster than this service can "
                          "answer them. Please wait a few seconds and try again.",
                "retry_after_sec": RATE_LIMIT_WINDOW_SEC,
                "request_id": rid,
            }), 429

        session_id = str(payload.get("session_id") or "").strip()[:200]
        missing_session = _session_required_response(session_id, rid)
        if missing_session is not None:
            return missing_session
        company_id = _parse_company_id(payload)

        denied = _company_auth_response(user_id, company_id, user_role)
        if denied is not None:
            return denied

        # Smalltalk short-circuits before the agent. Note none of these branches
        # calls SESSIONS.append: a greeting is not conversational context, and
        # appending a reset would immediately re-seed the history it just cleared.
        kind = classify_smalltalk(query)
        if kind is not None:
            _LOG.info("chat rid=%s user_id=%s role=%s intent=%s",
                      rid, user_id, user_role, kind)
            # Smalltalk needs no history, so this reports the session state
            # without counting the request as one that lost context.
            payload = {"intent": kind, "confidence": 1.0, "tool_calls": [],
                       "session_id": session_id or None,
                       "memory": "enabled" if session_id else "disabled",
                       "request_id": rid}
            if kind == "reset":
                cleared = bool(session_id) and SESSIONS.reset(user_id, session_id)
                payload["answer"] = reset_message(cleared)
                payload["session_cleared"] = cleared
            else:
                payload["answer"] = {
                    "help": help_message,
                    "greeting": greeting_message,
                    "thanks": thanks_message,
                    "bye": bye_message,
                }[kind]()
            return jsonify(payload)

        # History is fetched for THIS user only; a session id alone grants nothing.
        stateless = _note_stateless(session_id, rid, "/tmschat")
        history = SESSIONS.history(user_id, session_id)

        start = time.perf_counter()
        try:
            result = run_query(query, user_id=user_id, user_role=user_role, history=history)
        except Exception as exc:
            _LOG.exception("chat failed rid=%s user_id=%s err=%s", rid, user_id, exc)
            # Deliberately generic: exception text can carry SQL and connection detail.
            return jsonify({
                "error": "agent_failure",
                "message": "The assistant could not process that request. Please "
                           "retry; if it persists, quote the request id.",
                "request_id": rid,
            }), 500
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        final_answer = result.get("final_answer") or "No response generated."
        SESSIONS.append(user_id, session_id, query, final_answer)

        _LOG.info(
            "chat rid=%s user_id=%s role=%s session=%s intent=%s tools=%d ms=%.0f",
            rid, user_id, user_role, session_id or "-", result.get("intent"),
            len(result.get("tool_calls") or []), elapsed_ms,
        )
        return jsonify({
            "answer": final_answer,
            "intent": result.get("intent"),
            "filters": result.get("filters") or {},
            "confidence": result.get("confidence"),
            "tool_calls": result.get("tool_calls") or [],
            "errors": result.get("errors") or [],
            "elapsed_ms": round(elapsed_ms, 1),
            "session_id": session_id or None,
            "memory": "disabled" if stateless else "enabled",
            "warnings": [_NO_MEMORY_WARNING] if stateless else [],
            "request_id": rid,
        })

    @app.post("/tmschat/stream")
    def chat_stream():
        """Server-Sent Events: progress while the agent works, then the answer.

        Only PROGRESS is streamed. The answer is withheld until grounding has
        passed, because an answer that fails verification must be replaced, and a
        token already rendered on screen cannot be taken back.

        Event stream:
            event: status  data: {"stage": "...", "label": "..."}
            event: answer  data: {"answer": "...", "tool_calls": [...], ...}
            event: error   data: {"message": "..."}
            event: done    data: {}
        """
        rid = getattr(g, "request_id", "-")
        payload = request.get_json(silent=True) or {}
        query = str(payload.get("query") or payload.get("message") or "").strip()
        if not query:
            return jsonify({"error": "'query' is required", "request_id": rid}), 400
        if len(query) > MAX_QUERY_CHARS:
            return jsonify({"error": "query_too_long", "request_id": rid}), 413

        user_ctx = _resolve_request_user()
        if not isinstance(user_ctx, ResolvedUser):
            return user_ctx
        user_id, user_role = user_ctx.user_id, user_ctx.role

        if _rate_limited(f"user:{user_id}"):
            return jsonify({"error": "rate_limited",
                            "retry_after_sec": RATE_LIMIT_WINDOW_SEC,
                            "request_id": rid}), 429

        session_id = str(payload.get("session_id") or "").strip()[:200]
        missing_session = _session_required_response(session_id, rid)
        if missing_session is not None:
            return missing_session
        denied = _company_auth_response(user_id, _parse_company_id(payload), user_role)
        if denied is not None:
            return denied

        # Everything below runs after the request context closes, so capture the
        # values now rather than touching `request`/`g` inside the generator.
        #
        # Smalltalk is resolved first because a reset must take effect even if the
        # client disconnects before reading the stream - and because a greeting
        # neither reads nor writes history, so it must not be counted as a request
        # that lost its context. /tmschat short-circuits before its own check for
        # exactly that reason; counting differently here would make the two
        # endpoints disagree about the same number.
        smalltalk = classify_smalltalk(query)
        smalltalk_cleared = False
        if smalltalk == "reset":
            smalltalk_cleared = bool(session_id) and SESSIONS.reset(user_id, session_id)

        # This endpoint carried 88 of the 124 logged stateless requests while the
        # stateless check lived only on /tmschat, which is why nothing warned.
        stateless = smalltalk is None and _note_stateless(
            session_id, rid, "/tmschat/stream"
        )
        history = SESSIONS.history(user_id, session_id)
        started = time.perf_counter()

        def _sse(event: str, data: dict) -> str:
            return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"

        def generate():
            if smalltalk is not None:
                if smalltalk == "reset":
                    data = {"answer": reset_message(smalltalk_cleared),
                            "intent": "reset", "confidence": 1.0, "tool_calls": [],
                            "session_cleared": smalltalk_cleared}
                else:
                    data = {"answer": {
                        "help": help_message,
                        "greeting": greeting_message,
                        "thanks": thanks_message,
                        "bye": bye_message,
                    }[smalltalk](), "intent": smalltalk,
                        "confidence": 1.0, "tool_calls": []}
                data["memory"] = "enabled" if session_id else "disabled"
                yield _sse("answer", data)
                yield _sse("done", {"request_id": rid})
                return

            from agents.agent import run_agent_events

            final_answer = None
            try:
                for event, data in run_agent_events(query, user_id=user_id,
                                                    user_role=user_role, history=history):
                    if event == "answer":
                        final_answer = data.get("answer")
                        data["memory"] = "disabled" if stateless else "enabled"
                        if stateless:
                            data.setdefault("warnings", []).append(_NO_MEMORY_WARNING)
                    data.setdefault("request_id", rid)
                    yield _sse(event, data)
            except Exception as exc:
                _LOG.exception("stream failed rid=%s user_id=%s err=%s", rid, user_id, exc)
                yield _sse("error", {"message": "The assistant could not process that "
                                                "request.", "request_id": rid})

            if final_answer:
                SESSIONS.append(user_id, session_id, query, final_answer)

            elapsed = (time.perf_counter() - started) * 1000.0
            _LOG.info("stream rid=%s user_id=%s session=%s ms=%.0f",
                      rid, user_id, session_id or "-", elapsed)
            yield _sse("done", {"request_id": rid, "elapsed_ms": round(elapsed, 1),
                                "session_id": session_id or None,
                                "memory": "disabled" if stateless else "enabled"})

        return Response(
            generate(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",   # stop nginx buffering the stream
                "Connection": "keep-alive",
            },
        )

    @app.post("/tmschat/authorize")
    def chat_authorize():
        payload = request.get_json(silent=True) or {}
        user_ctx = _resolve_request_user()
        if not isinstance(user_ctx, ResolvedUser):
            return user_ctx
        denied = _company_auth_response(user_ctx.user_id, _parse_company_id(payload),
                                        user_ctx.role)
        if denied is not None:
            return denied
        return jsonify({"authorized": True, "request_id": getattr(g, "request_id", "-")})

    @app.post("/tmschat/reset")
    def chat_reset():
        payload = request.get_json(silent=True) or {}
        session_id = str(payload.get("session_id") or "").strip()[:200]
        if not session_id:
            return jsonify({"error": "'session_id' is required"}), 400

        # Identity is required so a caller can only clear their OWN session.
        if request.headers.get("X-User-Id") is None:
            return jsonify({"error": "authentication_required",
                            "message": "X-User-Id header is required"}), 401
        user_ctx = _resolve_request_user()
        if not isinstance(user_ctx, ResolvedUser):
            return user_ctx

        existed = SESSIONS.reset(user_ctx.user_id, session_id)
        return jsonify({"ok": True, "session_id": session_id, "cleared": existed,
                        "request_id": getattr(g, "request_id", "-")})

    @app.errorhandler(404)
    def _not_found(_e):
        return jsonify({"error": "not_found"}), 404

    @app.errorhandler(405)
    def _method_not_allowed(_e):
        return jsonify({"error": "method_not_allowed"}), 405

    @app.errorhandler(413)
    def _too_large(_e):
        return jsonify({"error": "request_too_large",
                        "max_bytes": MAX_CONTENT_LENGTH}), 413

    @app.errorhandler(500)
    def _server_error(_e):
        return jsonify({"error": "internal_error"}), 500

    return app


app = create_app()


if __name__ == "__main__":
    host = os.environ.get("TMS_API_HOST", "0.0.0.0")
    try:
        port = int(os.environ.get("TMS_API_PORT", "5001"))
    except ValueError:
        port = 5001
    debug = os.environ.get("TMS_API_DEBUG", "0") == "1"

    _LOG.info("starting tms-agent api host=%s port=%s debug=%s", host, port, debug)
    app.run(host=host, port=port, debug=debug, use_reloader=False)
