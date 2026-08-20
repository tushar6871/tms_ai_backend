"""Shared session / conversation memory for CLI and API.

History is selected by TOKEN BUDGET rather than a fixed turn count. The previous
implementation kept only the last 4 turns, so anything established earlier in a
conversation silently vanished - asking "which toilet did I say to focus on?"
six turns later returned "you did not specify one".

Recent turns are kept verbatim; older ones are folded into a compact digest of
the questions asked, so the subject of the conversation survives even when the
full text does not. No extra LLM call is involved: summarisation here is
deterministic truncation, because a second model round-trip per message is what
pushed the deployment into OpenAI's tokens-per-minute ceiling.
"""

from __future__ import annotations

from typing import List, Sequence, Tuple

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

ChatTurn = Tuple[str, str]  # (user question, assistant answer)

_DEFAULT_TOKEN_BUDGET = 2000
_DEFAULT_MAX_ANSWER_CHARS = 900


def _count_tokens(text: str) -> int:
    """Token estimate; falls back to a chars/4 heuristic if tiktoken is absent."""
    try:
        import tiktoken

        return len(tiktoken.get_encoding("o200k_base").encode(text))
    except Exception:
        return max(1, len(text) // 4)


def _budget() -> int:
    try:
        from config import get_settings

        return get_settings().tms_history_token_budget
    except Exception:
        return _DEFAULT_TOKEN_BUDGET


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def history_to_messages(
    history: Sequence[ChatTurn],
    *,
    max_turns: int | None = None,
    max_answer_chars: int = _DEFAULT_MAX_ANSWER_CHARS,
    token_budget: int | None = None,
) -> List:
    """Convert prior turns into LangChain messages within a token budget.

    ``max_turns`` is still honoured when given (callers and tests may pin it),
    otherwise as many recent turns as fit in ``token_budget`` are kept verbatim
    and the remainder are digested into one short system note.
    """
    turns = [t for t in history if (t[0] or "").strip()]
    if not turns:
        return []

    if max_turns is not None:
        turns = turns[-max_turns:]

    budget = token_budget if token_budget is not None else _budget()

    kept: List[ChatTurn] = []
    used = 0
    for user_q, answer in reversed(turns):  # newest first
        q = (user_q or "").strip()
        a = _truncate(answer or "", max_answer_chars)
        cost = _count_tokens(q) + _count_tokens(a)
        if kept and used + cost > budget:
            break
        used += cost
        kept.append((q, a))
    kept.reverse()

    msgs: List = []

    # Anything that did not fit becomes a one-line reminder of what was discussed,
    # so an early-established subject is not lost outright.
    dropped = turns[: len(turns) - len(kept)]
    if dropped:
        topics = "; ".join(_truncate(q, 80) for q, _a in dropped)
        msgs.append(
            SystemMessage(
                content=(
                    f"Earlier in this conversation the user asked about: {topics}. "
                    "Use this only to resolve references such as 'that toilet' or "
                    "'the one I mentioned'; re-query the database for any value."
                )
            )
        )

    for q, a in kept:
        msgs.append(HumanMessage(content=q))
        if a:
            msgs.append(AIMessage(content=a))
    return msgs
