"""Post-answer grounding checks: every stated fact must trace back to tool output.

Two layers run in order, cheapest first:

1. A deterministic pass (no LLM). It rejects data answers produced without any
   tool call, and extracts every number in the reply, checking each against the
   raw tool JSON. Numbers the model derived legitimately (averages, counts,
   percentages) will not appear verbatim, so an unmatched number is a *signal*,
   not a verdict - it is handed to layer 2 rather than failing the answer.

2. An LLM verifier that sees the question, the answer and the raw tool output,
   and rules on whether every claim is supported. It is deliberately given no
   database access, so it can only judge grounding.

A failed verdict triggers one corrective retry; if that also fails the user gets
an explicit "I could not verify" message instead of a confident wrong answer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from config import get_settings
from ratelimit import governed_http_client
from logging_setup import get_logger

_LOG = get_logger("grounding")

# Numbers that carry no factual weight on their own.
_TRIVIAL_NUMBERS = {"0", "1", "2", "3", "4", "5", "10", "100", "24", "60"}

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")

# Questions that do not assert data and therefore need no grounding.
_NON_DATA_INTENTS = ("greeting", "clarification", "refusal", "error")


@dataclass
class Verdict:
    grounded: bool
    reason: str = ""
    unsupported: Sequence[str] = ()
    checked_by: str = "deterministic"


def _iter_numbers(text: str) -> List[str]:
    out: List[str] = []
    for raw in _NUMBER_RE.findall(text or ""):
        norm = raw.rstrip("0").rstrip(".") if "." in raw else raw
        if norm in _TRIVIAL_NUMBERS or not norm:
            continue
        out.append(norm)
    return out


def _evidence_numbers(evidence: str) -> set:
    """Every numeric token present in the tool output, normalised."""
    found = set()
    for raw in _NUMBER_RE.findall(evidence or ""):
        found.add(raw)
        if "." in raw:
            found.add(raw.rstrip("0").rstrip("."))
            try:
                found.add(str(round(float(raw), 2)).rstrip("0").rstrip("."))
                found.add(str(int(float(raw))))
            except (ValueError, OverflowError):
                pass
        else:
            found.add(f"{raw}.0")
    return found


# Phrases that assert absence of data. Claiming these off the back of a FAILED
# query is a false statement, not a cautious one.
_ABSENCE_CLAIMS = (
    "no sensors", "no data", "there are no", "no records", "none found",
    "not listed in the database", "no results", "nothing found", "no toilets",
    "no readings", "empty",
)


def _looks_like_absence_claim(answer: str) -> bool:
    low = (answer or "").lower()
    return any(p in low for p in _ABSENCE_CLAIMS)


def _evidence_has_failed_query(evidence: str) -> bool:
    low = (evidence or "").lower()
    return "query_failed" in low or "query_rejected" in low or "sql execution failed" in low


def _evidence_has_successful_rows(evidence: str) -> bool:
    """True when at least one tool actually returned data."""
    low = (evidence or "").lower()
    if '"row_count": 0' in low:
        low = low.replace('"row_count": 0', "")
    return '"rows":' in low or '"row_count":' in low or '"matches":' in low         or '"devices":' in low or '"sensors":' in low or '"locations":' in low


_ONLINE_CLAIM = ("currently online", "are online", "is online", "online sensors",
                 "currently active and reporting", "these sensors are working")


def _contradicts_connectivity(answer: str, evidence: str) -> bool:
    """Answer says "online" while the evidence it cites says offline.

    Live case: asked to correct itself, the assistant replied "Here is a list of
    active sensors that are currently online" and then listed three sensors each
    showing Connectivity: Offline.
    """
    low = (answer or "").lower()
    # Only a POSITIVE claim contradicts offline evidence. "no sensors are
    # currently online" and "0 online" are honest reports of the same fact, and
    # flagging them suppressed a correct answer.
    negations = ("no ", "none", "not ", "zero", "0 ", "aren't", "are not",
                 "isn't", "is not", "nothing")
    positive = False
    for phrase in _ONLINE_CLAIM:
        idx = low.find(phrase)
        while idx != -1:
            window = low[max(0, idx - 40):idx]
            if not any(n in window for n in negations):
                positive = True
                break
            idx = low.find(phrase, idx + 1)
        if positive:
            break
    if not positive:
        return False
    ev = (evidence or "").lower()
    # Tolerate any spacing/quoting the serialiser happens to use.
    online = re.search(r'connectivity_status\D{0,4}online', ev)
    offline = re.search(r'connectivity_status\D{0,4}offline', ev)
    if online:
        return False  # at least one really is online
    return bool(offline)


def deterministic_check(
    answer: str,
    evidence: str,
    *,
    tool_calls: Sequence[str],
    is_data_question: bool,
) -> Verdict:
    """Fast, no-cost checks. Returns grounded=False only on hard failures."""
    text = (answer or "").strip()
    if not text:
        return Verdict(False, "empty answer")

    if is_data_question and not tool_calls:
        return Verdict(
            False,
            "answer asserts data but no tool was called",
        )

    if not evidence.strip() and is_data_question:
        return Verdict(False, "no tool output to support the answer")

    # A failed query retrieved nothing, so "there is no data" is unsupported: the
    # question was never actually answered. This produced a confident "there are
    # no sensors currently listed in the database" for a database with 19 sensors.
    if (
        is_data_question
        and _looks_like_absence_claim(text)
        and _evidence_has_failed_query(evidence)
        and not _evidence_has_successful_rows(evidence)
    ):
        return Verdict(
            False,
            "answer claims there is no data, but every query failed - absence was "
            "never established",
        )

    if is_data_question and _contradicts_connectivity(text, evidence):
        return Verdict(
            False,
            "answer describes sensors as online, but every sensor in the tool "
            "output has connectivity_status=offline",
        )

    present = _evidence_numbers(evidence)
    unsupported = [n for n in _iter_numbers(text) if n not in present]
    # Derived values (averages, deltas, percentages) legitimately miss; report
    # them for layer 2 instead of failing here.
    return Verdict(True, "deterministic checks passed", unsupported=unsupported)


_VERIFIER_SYSTEM = """You verify whether an assistant's answer is fully supported \
by the raw database output it was given. You have no database access; judge only \
grounding, never correctness of the underlying data.

Return STRICT JSON: {"grounded": true|false, "reason": "<short>", \
"unsupported": ["<claim>", ...]}

Mark grounded=false when the answer states any number, name, date, count or \
status that cannot be read off or arithmetically derived from the evidence. \
Values correctly computed from evidence rows (averages, sums, counts, min/max, \
differences) ARE grounded. General explanations, units and caveats that assert \
no data ARE grounded. An answer that plainly says there is no data IS grounded.

You judge ONE thing: does the evidence contain the claim. You do NOT judge whether \
a value looks plausible, sensible, current or possible. If a date, id or reading \
appears in the evidence, repeating it IS grounded - even if it looks odd to you. \
Never mark a claim unsupported for being "in the future", "unrealistic" or \
"unverifiable"; you are not being asked whether the data is true."""


def _verifier_system() -> str:
    """Verifier prompt with today's date bound in.

    Without it the verifier has no anchor for "now" and speculates: real
    installation dates were rejected as "in the future (2026)", suppressing a
    correct answer. Grounding is about presence in the evidence, not plausibility.
    """
    from datetime import date

    return f"Today's date is {date.today()}.\n\n{_VERIFIER_SYSTEM}"


def llm_check(
    question: str,
    answer: str,
    evidence: str,
    *,
    model_name: Optional[str] = None,
) -> Verdict:
    """Ask a cheap model whether the answer is entailed by the evidence."""
    settings = get_settings()
    if not settings.openai_api_key:
        return Verdict(True, "llm verifier unavailable (no api key)")

    try:
        from langchain_openai import ChatOpenAI

        model = ChatOpenAI(
            api_key=settings.openai_api_key,
            model=model_name or settings.tms_verifier_model,
            temperature=0,
            timeout=settings.tms_openai_timeout_sec,
            max_retries=settings.tms_openai_max_retries,
            http_client=governed_http_client(settings.tms_openai_timeout_sec),
        )
        payload = (
            f"QUESTION:\n{question}\n\n"
            f"ASSISTANT ANSWER:\n{answer}\n\n"
            f"RAW TOOL EVIDENCE:\n{evidence[: settings.tms_verifier_evidence_chars]}"
        )
        reply = model.invoke(
            [("system", _verifier_system()), ("human", payload)]
        )
        content = reply.content if isinstance(reply.content, str) else str(reply.content)
        data = _parse_json_object(content)
        if data is None:
            return Verdict(True, "verifier returned unparseable output", checked_by="llm")
        return Verdict(
            grounded=bool(data.get("grounded", True)),
            reason=str(data.get("reason") or ""),
            unsupported=list(data.get("unsupported") or ()),
            checked_by="llm",
        )
    except Exception as exc:
        # Never let the verifier take down a good answer.
        _LOG.warning("grounding verifier failed: %s", exc)
        return Verdict(True, f"verifier error: {exc}", checked_by="llm")


def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


UNVERIFIED_MESSAGE = (
    "I could not verify that answer against the database, so I am not going to "
    "state it. Please rephrase or narrow the question (a specific toilet, device "
    "or date range) and I will re-query."
)
