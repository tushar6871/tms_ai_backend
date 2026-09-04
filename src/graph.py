"""Entry point for the agentic TMS chatbot.

`build_graph()` returns an object exposing `.invoke(state)` so the existing
callers (`main.py`, `api.py`, `chat_cli.py`) keep working unchanged. Internally
this delegates to the LLM tool-calling agent in `agents.agent`.

There is deliberately no pre-router here. Intent detection, place resolution and
follow-up binding are the model's job, using DB-backed tools (`resolve_name`,
`my_access`, `query_database`). The previous regex gate rejected valid questions
before the agent ever ran - e.g. it read the pronoun in "...gas stats for this"
as a place name and answered "this place is not there".
"""

from __future__ import annotations

from typing import Any, Dict

from agents.agent import run_agent
from greeting import (bye_message, classify_smalltalk, greeting_message,
                      help_message, reset_message, thanks_message)
from logging_setup import get_logger

_LOG = get_logger("graph")


class _AgentApp:
    """Adapter that maps the old GraphState contract onto the agent."""

    def invoke(self, state: Dict[str, Any]) -> Dict[str, Any]:
        user_query = str(state.get("user_query") or "")
        user_id = int(state.get("user_id", 1) or 1)
        user_role = str(state.get("user_role", "") or "")
        history = state.get("history") or []

        # Bare greeting, help, thanks or reset: instant reply, no LLM / DB hop.
        kind = classify_smalltalk(user_query)
        if kind is not None:
            answer = {
                "help": help_message,
                "greeting": greeting_message,
                "thanks": thanks_message,
                "bye": bye_message,
                "reset": reset_message,
            }[kind]()
            out = {
                **state,
                "final_answer": answer,
                "intent": kind,
                "filters": {},
                "confidence": 1.0,
                "tool_calls": [],
                "errors": [],
            }
            if kind == "reset":
                # This adapter owns no session store; the caller holds the
                # history and is the only thing that can drop it.
                out["clear_history"] = True
            return out

        result = run_agent(
            user_query,
            user_id=user_id,
            user_role=user_role,
            history=history,
        )
        return {**state, **result}


def build_graph() -> _AgentApp:
    return _AgentApp()
