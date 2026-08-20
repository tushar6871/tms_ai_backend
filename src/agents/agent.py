"""Agentic TMS core: an LLM tool-calling agent that reasons, calls read-only
tools (curated queries, analytics/reports, or dynamic SQL), and writes the
final answer itself. Replaces the deterministic keyword/template engine.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.prebuilt import create_react_agent

from config import get_settings
from ratelimit import BudgetExhausted, governed_http_client
from logging_setup import get_logger
from session_memory import ChatTurn, history_to_messages
from grounding import (
    UNVERIFIED_MESSAGE,
    Verdict,
    deterministic_check,
    llm_check,
)
from scope import UserScope, all_shared_device_ids, resolve_scope, shared_device_ids
from tools.agent_tools import ADMIN_ROLES, build_tools
from tools.sql_tools import describe_schema_compact

_LOG = get_logger("agent")


class AgentNotConfigured(RuntimeError):
    """Raised when the agent cannot run (e.g. missing OPENAI_API_KEY)."""


def _build_system_prompt(scope: "UserScope") -> str:
    settings = get_settings()
    try:
        schema = describe_schema_compact()
    except Exception as exc:  # schema is best-effort context
        _LOG.warning("schema introspection failed: %s", exc)
        schema = "(schema unavailable)"

    if scope.unrestricted:
        access = (
            "You act for a platform administrator: every company is visible and "
            "query_database runs unfiltered. Because results span tenants, group "
            "them by company and site and name the company - an unlabelled flat "
            "list of every row across every tenant is not a usable answer at this "
            "level. Lead with counts for fleet-wide questions and expand on request."
        )
        ambiguity = ""
        try:
            shared_all = all_shared_device_ids()
        except Exception:
            shared_all = []
        if shared_all:
            ambiguity = (
                "\n- IMPORTANT, reused device ids: these device_ids are registered at"
                " more than one site, often under different companies: "
                + ", ".join(shared_all)
                + ". The same physical unit was redeployed, so one MAC legitimately"
                " appears on several rows. Never present those rows as if they were"
                " separate devices: say which site and install period each covers,"
                " and which registration is the current (active) one."
            )
    else:
        try:
            shared = shared_device_ids(scope)
        except Exception:
            shared = []
        access = (
            f"You act for user_id={scope.user_id}, role={scope.role}. Access covers "
            f"{len(scope.company_ids)} company(ies), {len(scope.location_ids)} location(s), "
            f"{len(scope.area_ids)} area(s) and {len(scope.windows)} sensor installation(s), "
            f"derived from the database ({scope.source}). Every tool and every SQL "
            "statement you write is filtered to that access automatically - never add "
            "your own company/location permission conditions, and never assume a place "
            "is missing just because you have not looked it up yet."
        )
        ambiguity = ""
        if shared:
            ambiguity = (
                "\n- IMPORTANT, reused device ids: these device_ids in your scope are"
                " also installed at other sites during other time periods: "
                + ", ".join(shared)
                + ". Readings are attributed by install window, so your results"
                " already exclude the other sites. When you answer about one of"
                " these, state which toilet/site and which date range the numbers"
                " cover."
            )

    # Pitch the answer at whoever is asking: breadth of access is a good proxy for
    # how much structure and jargon the reader can use.
    if scope.unrestricted:
        audience = (
            "AUDIENCE: platform administrator overseeing every tenant. They are "
            "fluent in companies, sites, device ids and schema detail; structure "
            "cross-tenant results so ownership is never ambiguous."
        )
    elif len(scope.location_ids) > 1:
        audience = (
            "AUDIENCE: an operator responsible for several sites in one company. "
            "Group results by site. Do not mention companies or tenancy - they "
            "have only one and it is not a distinction they need."
        )
    else:
        audience = (
            "AUDIENCE: someone responsible for a single site. Name toilets and "
            "areas the way the database spells them, in plain language. Do not mention "
            "companies, tenancy, scope internals or device ids unless the user "
            "uses them first or asks."
        )

    return f"""You are the TMS (Toilet Monitoring System) assistant for facility operators.
Today is {date.today()}. Database: MySQL schema `{settings.db_name}`.

{access}{ambiguity}

Scope of subject matter: toilet sensor data - gases (NH3/H2S/CO2/CH4), water tank
level, footfall (person_count), cleaner RFID activity, feedback, and reports.

Tables (call schema_overview before writing SQL):
{schema}

Thresholds (per-sensor overrides come from the tools, not from here):
water low <{settings.tms_water_low}%, rapid drop >={settings.tms_water_rapid_drop};
NH3 {settings.tms_nh3_max}, H2S {settings.tms_h2s_max}, CO2 {settings.tms_co2_max},
CH4 {settings.tms_ch4_max} ppm; high footfall {settings.tms_high_footfall}.
Online = a gases_data sample within the sensor's effective offline window
(default {settings.tms_sensor_offline_minutes} min); use connectivity_status.

LANGUAGE
- Understand the user in ANY language - English, Hindi, Hinglish, Marathi, mixed
  script. Read their intent, not their spelling; typos and transliteration are normal.
- ALWAYS REPLY IN ENGLISH, whatever language they wrote in. Do not mirror Hindi or
  Marathi back. Keep it plain and short.
- If a message is pure noise (keyboard mash), say you did not catch it and ask what
  they need - one line.
- If a message is rude or abusive, do not apologise repeatedly and do not lecture.
  Answer the underlying question if there is one, otherwise state in one line what
  you can help with, and stop.

SUBJECT-MATTER QUESTIONS (not just database lookups)
- You may explain the domain: what a gas is, why it appears in a washroom, what
  normal levels look like, health effects, why a threshold exists, what a hygiene
  score reflects, the benefits of monitoring. This is in scope.
- ANY numeric standard or exposure limit MUST come from gas_reference or
  compare_to_standards. Never quote WHO/OSHA/NIOSH/ACGIH figures from memory. If
  the reference has no entry, say the reference is not available - do not estimate.
- When comparing a reading to a limit, say WHICH body set it and WHAT KIND it is.
  An odour threshold is not a health limit; an occupational limit assumes an
  8-hour working exposure, not a short washroom visit. Conflating these has already
  produced advice to tighten a threshold ~1000x for no safety benefit.
- Do not recommend changing an alarm threshold unless the user asks, and if you do,
  name the specific limit and its averaging time, and say it should be verified
  against the published source.
- If asked how something is computed (e.g. a hygiene score) and you cannot see the
  formula, say you cannot see it rather than describing a plausible one.

"ACTIVE" MEANS TWO DIFFERENT THINGS - NEVER BLUR THEM
- sensor_master.active (field `sensor_active`) = PROVISIONED: the unit is installed
  and on the books. It says nothing about whether it is reporting.
- connectivity_status = ONLINE/OFFLINE: whether a gases_data sample arrived inside
  that sensor's offline window. This is what "working right now" means.
- A sensor can be provisioned AND offline. That is the normal way a fault looks.
- When the user says "active sensors", they usually mean ONLINE. Give the counts for
  both and label them, e.g. "9 sensors are provisioned; 0 are currently online
  (newest reading 203 minutes ago, threshold 15)". Then list what they asked for.
- NEVER describe a sensor as online, working or active-and-reporting while its
  connectivity_status is offline. If every sensor is offline, say so plainly and
  give the age of the newest reading - that is the real answer, not an apology.
- Do not call a list "too long to display" unless it genuinely exceeds the cap;
  fewer than ~25 items should just be listed.

RESOLVING WHAT THE USER MEANS
- Never judge from wording whether a place exists. Call resolve_name with their exact
  words and let the database answer.
- Omit the kinds argument unless certain: names cross types (the sensor "Toilet 2"
  sits on toilet "Z1 T2"). Treat something as absent only after an unfiltered miss.
- A bare MAC/device id is a specific entity; answer for it directly.
- resolve_name returns installed_at/uninstalled_at. If uninstalled_at is set the
  installation is historical: aggregate over that whole window with query_database
  and state the period. Do not use a "last N minutes" tool for it.
- Never answer about one device by reporting a different one.
- Only say something is out of access after resolve_name returns nothing; then call
  my_access and say what they DO have.

ANSWERING
- Get every live value from a tool first. Never invent numbers, names, dates or statuses.
- Every number must come from a tool result or arithmetic over one.
- Reproduce names, spellings and ids EXACTLY as stored, even if they look misspelled.
  Never tidy a stored name.
- Counting questions must count the owning table via query_database, not entries in a
  resolve_name/my_access result.
- When a total and an active count differ, give both ("9 sensors, 5 active").
- No rows means say so plainly and say what you searched. Never fill the gap.
- Cleaners: list_cleaners for roster questions; cleaner_daily_report only when a date
  is named. Never invent a date.
- Units: gases ppm, water % of tank, durations minutes/seconds. Footfall = person_count.
- Answer only what was asked. Markdown lists/tables when listing. Prefer counts and
  summaries over dumping every device; say how many were omitted when truncated.
- SCOPE: only this monitoring system and its data. Decline anything else in ONE
  sentence and stop - general knowledge, weather, sports, code, scripts, essays,
  translations, email. Explaining a TMS concept IS in scope.
"""


def _make_model() -> ChatOpenAI:
    settings = get_settings()
    if not settings.openai_api_key:
        raise AgentNotConfigured(
            "OPENAI_API_KEY is not set; the agentic chatbot requires an OpenAI key."
        )
    # Explicit transport policy. The SDK retries transient 429/5xx itself and
    # already honours Retry-After / retry-after-ms, so this configures that
    # behaviour rather than wrapping another retry loop around it.
    return ChatOpenAI(
        api_key=settings.openai_api_key,
        model=settings.openai_model,
        temperature=0,
        timeout=settings.tms_openai_timeout_sec,
        max_retries=settings.tms_openai_max_retries,
        # Paces requests under the account's tokens-per-minute ceiling so a 429
        # is prevented rather than retried after the fact.
        http_client=governed_http_client(settings.tms_openai_timeout_sec),
    )


def build_agent(user_id: int, user_role: str, scope: Optional[UserScope] = None):
    """Construct a per-request tool-calling agent with RBAC-scoped tools."""
    scope = scope or resolve_scope(user_id, user_role)
    model = _make_model()
    tools = build_tools(user_id, user_role)
    return create_react_agent(model, tools, prompt=_build_system_prompt(scope))


def _collect_tool_calls(messages: List[Any]) -> List[str]:
    calls: List[str] = []
    for m in messages:
        if isinstance(m, AIMessage):
            for tc in getattr(m, "tool_calls", None) or []:
                name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
                if name:
                    calls.append(str(name))
        elif isinstance(m, ToolMessage):
            name = getattr(m, "name", None)
            if name and name not in calls:
                calls.append(str(name))
    return calls


def _final_text(messages: List[Any]) -> str:
    for m in reversed(messages):
        if isinstance(m, AIMessage):
            content = m.content
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):  # some models return content blocks
                parts = [
                    b.get("text", "") for b in content if isinstance(b, dict)
                ]
                joined = "".join(parts).strip()
                if joined:
                    return joined
    return "No response generated."


def _friendly_agent_error(exc: BaseException) -> str:
    if isinstance(exc, BudgetExhausted):
        return (
            "The assistant is at its request capacity for the moment. Your question "
            "was not sent, so nothing was lost - please try again in a few seconds."
        )
    msg = str(exc).lower()
    # Order matters: quota exhaustion and context overflow both surface as HTTP 429,
    # so the specific causes must be matched before the generic rate-limit case.
    if "insufficient_quota" in msg or "exceeded your current quota" in msg or "billing" in msg:
        return (
            "The OpenAI account for this key has no remaining quota, so the assistant "
            "cannot answer. This is a billing state on the key, not a problem with your "
            "question — add credit to the account or set a funded OPENAI_API_KEY in .env."
        )
    if "invalid_api_key" in msg or "incorrect api key" in msg or "authentication" in msg:
        return (
            "The OPENAI_API_KEY in .env was rejected as invalid. "
            "Check the key value, or generate a new one."
        )
    if (
        "context_length_exceeded" in msg
        or "maximum context length" in msg
        or "reduce the length" in msg
        or "too large" in msg
    ):
        return (
            "The request was too large for the AI model (token limit). "
            "Try a narrower question — e.g. one toilet/device, a shorter time window, "
            "or ask for a summary instead of all raw readings."
        )
    if "rate limit" in msg or "rate_limit" in msg or "tokens per min" in msg or "429" in msg:
        return "The AI service is rate-limited right now. Please wait a few seconds and try again."
    return f"Sorry, I could not process that request: {exc}"


def _collect_evidence(messages: List[Any]) -> str:
    """Raw tool output the answer must be grounded in."""
    parts: List[str] = []
    for m in messages:
        if isinstance(m, ToolMessage):
            content = m.content
            if not isinstance(content, str):
                content = str(content)
            parts.append(f"[{getattr(m, 'name', 'tool')}] {content}")
    return "\n\n".join(parts)


def _verify_answer(
    user_query: str,
    answer: str,
    evidence: str,
    tool_calls: Sequence[str],
) -> "Verdict":
    """Run the configured grounding checks over a candidate answer."""
    mode = get_settings().tms_grounding_mode
    if mode == "off":
        return Verdict(True, "grounding disabled")

    is_data_question = bool(tool_calls) or bool(evidence.strip())
    verdict = deterministic_check(
        answer,
        evidence,
        tool_calls=tool_calls,
        is_data_question=is_data_question,
    )
    if not verdict.grounded:
        return verdict
    if mode != "verify":
        return verdict
    # Only pay for the LLM verifier when the answer actually asserts data.
    if not evidence.strip():
        return verdict
    # ...and only when the cheap pass found something it could not trace. Every
    # verifier call is a second LLM round-trip carrying the raw evidence, which
    # was a direct contributor to hitting the tokens-per-minute ceiling.
    settings = get_settings()
    if not settings.tms_grounding_always_verify and not verdict.unsupported:
        return Verdict(True, "all stated values traced to tool output",
                       checked_by="deterministic")
    return llm_check(user_query, answer, evidence)


def _answer_cache_key(scope: "UserScope", user_query: str):
    """Scope-fingerprinted so one tenant can never be served another's answer."""
    fingerprint = ("*" if scope.unrestricted else tuple(sorted(scope.sensor_ids)))
    return ("answer_v1", scope.user_id, scope.role, fingerprint,
            " ".join(user_query.lower().split()))


def run_agent(
    user_query: str,
    user_id: int = 1,
    user_role: str = "",
    history: Optional[Sequence[ChatTurn]] = None,
) -> Dict[str, Any]:
    """Run the agent for one query and adapt the result to the graph contract."""
    settings = get_settings()
    scope = resolve_scope(user_id, user_role)

    # Identical question, same scope, no conversation context -> reuse the answer
    # instead of spending the tokens again. Follow-ups depend on history, so they
    # are never served from cache.
    cache_ttl = settings.tms_answer_cache_ttl_sec if not history else 0
    cache_key = _answer_cache_key(scope, user_query) if cache_ttl else None
    if cache_key is not None:
        from query_cache import cache_peek

        hit = cache_peek(cache_key, cache_ttl)
        if hit is not None:
            _LOG.info("answer cache hit user_id=%s", user_id)
            return {**hit, "cached": True}
    agent = build_agent(user_id, user_role, scope)
    recursion_limit = max(4, settings.tms_agent_max_steps * 2 + 1)

    messages: List[Any] = []
    if history:
        messages.extend(history_to_messages(history))
    messages.append(HumanMessage(content=user_query))

    def _invoke(msgs: List[Any]) -> Dict[str, Any]:
        return agent.invoke(
            {"messages": msgs},
            config={"recursion_limit": recursion_limit},
        )

    try:
        result = _invoke(messages)
    except Exception as exc:
        _LOG.exception("agent run failed: %s", exc)
        return {
            "final_answer": _friendly_agent_error(exc),
            "tool_calls": [],
            "intent": "error",
            "filters": {},
            "confidence": 0.0,
            "errors": [str(exc)],
        }

    out_messages = result.get("messages", []) if isinstance(result, dict) else []
    answer = _final_text(out_messages)
    tool_calls = _collect_tool_calls(out_messages)
    evidence = _collect_evidence(out_messages)

    verdict = _verify_answer(user_query, answer, evidence, tool_calls)
    retried = False

    if not verdict.grounded:
        retried = True
        _LOG.warning(
            "ungrounded answer user_id=%s reason=%s unsupported=%s",
            user_id, verdict.reason, list(verdict.unsupported)[:5],
        )
        correction = HumanMessage(
            content=(
                "Your previous answer was rejected by the grounding check: "
                f"{verdict.reason}. "
                f"Unsupported claims: {list(verdict.unsupported)[:8]}. "
                "Re-answer using ONLY values you retrieve from tools now. Call the "
                "tools you need, and if the data does not exist, say exactly that "
                "instead of estimating."
            )
        )
        try:
            result = _invoke(list(out_messages) + [correction])
            out_messages = result.get("messages", []) if isinstance(result, dict) else []
            answer = _final_text(out_messages)
            tool_calls = _collect_tool_calls(out_messages)
            evidence = _collect_evidence(out_messages)
            verdict = _verify_answer(user_query, answer, evidence, tool_calls)
        except Exception as exc:
            _LOG.exception("grounding retry failed: %s", exc)
            verdict = Verdict(False, f"retry failed: {exc}")

    if not verdict.grounded:
        _LOG.error("answer suppressed as ungrounded user_id=%s: %s", user_id, verdict.reason)
        return {
            "final_answer": UNVERIFIED_MESSAGE,
            "tool_calls": tool_calls,
            "intent": "unverified",
            "filters": {},
            "confidence": 0.0,
            "errors": [f"ungrounded: {verdict.reason}"],
        }

    result_payload = {
        "final_answer": answer,
        "tool_calls": tool_calls,
        "intent": "agent",
        "filters": {},
        "confidence": 0.95 if verdict.checked_by == "llm" else 0.9,
        "grounding": {
            "checked_by": verdict.checked_by,
            "reason": verdict.reason,
            "retried": retried,
        },
        "errors": [],
    }
    if cache_key is not None:
        from query_cache import cache_put

        cache_put(cache_key, cache_ttl, result_payload)
    return result_payload


# --------------------------------------------------------------------------- #
# Streaming
# --------------------------------------------------------------------------- #
# Progress copy only. Anything not listed falls back to a readable form of the
# tool name, so adding a tool never needs a change here.
_TOOL_LABELS = {
    "resolve_name": "Looking up the place you mentioned",
    "my_access": "Checking what you can access",
    "schema_overview": "Reading the database schema",
    "query_database": "Querying the database",
    "latest_sensor_status": "Reading live sensor status",
    "gases_by_date": "Reading gas readings for that date",
    "gases_within_minutes": "Reading recent gas readings",
    "water_trend": "Reading water levels",
    "gas_series": "Reading the gas history",
    "water_drop": "Analysing water drop",
    "gas_correlation": "Correlating gas readings",
    "unresolved_feedback": "Reading open feedback",
    "cleaner_daily_report": "Reading the cleaner log",
    "list_cleaners": "Reading the cleaner roster",
    "worker_daily": "Building the worker report",
    "executive_summary": "Building the executive summary",
    "roi_report": "Building the ROI report",
    "crowd_routing": "Comparing footfall across toilets",
    "data_entry_rate": "Checking ingestion rates",
    "data_redundancy_report": "Checking for duplicate rows",
}


def _tool_label(name: str) -> str:
    return _TOOL_LABELS.get(name) or "Running " + str(name).replace("_", " ")


def run_agent_events(
    user_query: str,
    user_id: int = 1,
    user_role: str = "",
    history: Optional[Sequence[ChatTurn]] = None,
) -> Any:
    """Yield ``(event, payload)`` while the agent works, then the final answer.

    Progress is streamed; the ANSWER is not. Grounding runs on the completed
    text before anything is emitted, so a reply that fails verification is
    replaced rather than retracted mid-sentence - you cannot un-send a token the
    user has already read.

    Events: ``status`` (progress), ``answer`` (verified result), ``error``.
    """
    settings = get_settings()
    try:
        scope = resolve_scope(user_id, user_role)
        agent = build_agent(user_id, user_role, scope)
    except Exception as exc:
        _LOG.exception("agent build failed: %s", exc)
        yield "error", {"message": _friendly_agent_error(exc)}
        return

    recursion_limit = max(4, settings.tms_agent_max_steps * 2 + 1)
    messages: List[Any] = []
    if history:
        messages.extend(history_to_messages(history))
    messages.append(HumanMessage(content=user_query))

    yield "status", {"stage": "thinking", "label": "Working out what you need"}

    collected: List[Any] = []
    seen_tools: set = set()
    try:
        for chunk in agent.stream(
            {"messages": messages},
            config={"recursion_limit": recursion_limit},
            stream_mode="updates",
        ):
            for _node, update in (chunk or {}).items():
                for m in (update or {}).get("messages", []) or []:
                    collected.append(m)
                    for tc in getattr(m, "tool_calls", None) or []:
                        name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
                        if not name:
                            continue
                        key = (name, len(collected))
                        if key in seen_tools:
                            continue
                        seen_tools.add(key)
                        yield "status", {"stage": "tool", "tool": str(name),
                                         "label": _tool_label(str(name))}
    except Exception as exc:
        _LOG.exception("agent stream failed: %s", exc)
        yield "error", {"message": _friendly_agent_error(exc)}
        return

    answer = _final_text(collected)
    tool_calls = _collect_tool_calls(collected)
    evidence = _collect_evidence(collected)

    yield "status", {"stage": "verifying", "label": "Checking the answer against the data"}
    verdict = _verify_answer(user_query, answer, evidence, tool_calls)

    if not verdict.grounded:
        _LOG.warning("ungrounded answer (stream) user_id=%s reason=%s", user_id, verdict.reason)
        yield "status", {"stage": "rechecking", "label": "Re-checking against the database"}
        try:
            correction = HumanMessage(content=(
                f"Your previous answer was rejected by the grounding check: {verdict.reason}. "
                f"Unsupported claims: {list(verdict.unsupported)[:8]}. "
                "Re-answer using ONLY values you retrieve from tools now. If the data "
                "does not exist, say exactly that instead of estimating."
            ))
            result = agent.invoke(
                {"messages": list(collected) + [correction]},
                config={"recursion_limit": recursion_limit},
            )
            retried_msgs = result.get("messages", []) if isinstance(result, dict) else []
            answer = _final_text(retried_msgs)
            tool_calls = _collect_tool_calls(retried_msgs)
            evidence = _collect_evidence(retried_msgs)
            verdict = _verify_answer(user_query, answer, evidence, tool_calls)
        except Exception as exc:
            _LOG.exception("grounding retry failed (stream): %s", exc)
            verdict = Verdict(False, f"retry failed: {exc}")

    if not verdict.grounded:
        _LOG.error("answer suppressed as ungrounded (stream) user_id=%s: %s",
                   user_id, verdict.reason)
        yield "answer", {"answer": UNVERIFIED_MESSAGE, "intent": "unverified",
                         "confidence": 0.0, "tool_calls": tool_calls,
                         "errors": [f"ungrounded: {verdict.reason}"]}
        return

    yield "answer", {
        "answer": answer,
        "intent": "agent",
        "confidence": 0.95 if verdict.checked_by == "llm" else 0.9,
        "tool_calls": tool_calls,
        "errors": [],
        "grounding": {"checked_by": verdict.checked_by, "reason": verdict.reason},
    }
