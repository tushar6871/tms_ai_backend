"""Fast paths that need no DB or LangGraph hop: greetings, help and chat commands.

Matching used to be exact set membership (``query.lower() in GREETING_WORDS``)
duplicated at five call sites. "Hii" and "hello!" missed every time and were sent
to the LLM, which answered with a generic assistant greeting instead of this
product's own; "clear" missed too and tripped the prompt's noise rule ("I didn't
catch that"). :func:`classify_smalltalk` is the single normaliser all five sites
now call, so they cannot drift apart again.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

# "help" and "start" used to live in GREETING_WORDS, so asking for help returned
# the generic greeting instead of anything useful. They now route to help_message().
GREETING_WORDS = frozenset({"hi", "hello", "hey", "yo", "hiya", "hey there",
                            "good morning", "good afternoon", "good evening",
                            "namaste", "hola"})

HELP_WORDS = frozenset({"help", "/help", "?", "start", "what can you do",
                        "what can i ask"})

# Bare acknowledgements. "fine" reached the agent, which judged it noise and
# replied "I didn't catch what you need" - to a user who was simply saying they
# were happy with the last answer. Deliberately excludes "yes"/"yeah"/"sure":
# those answer a question the assistant just asked ("shall I list the rest?")
# and must reach the agent with the conversation history behind them.
THANKS_WORDS = frozenset({"thanks", "thank you", "thankyou", "ty", "thx", "tnx",
                          "ok", "okay", "k", "got it", "great", "nice", "cool",
                          "perfect", "done", "fine", "good", "very good",
                          "alright", "all right", "understood", "noted",
                          # Hinglish/Marathi acknowledgements, same intent
                          "acha", "accha", "achha", "theek hai", "thik hai",
                          "badhiya"})

BYE_WORDS = frozenset({"bye", "goodbye", "see you", "cya", "good night", "gn"})

# In-band conversation reset. The HTTP API exposes /tmschat/reset as well, but a
# user typing "clear" into the chat box means the same thing and used to get
# "I didn't catch that".
RESET_WORDS = frozenset({"clear", "clear chat", "clear memory", "clear history",
                         "reset", "reset memory", "reset chat", "start over",
                         "new chat", "forget", "forget it"})

_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_RUN_RE = re.compile(r"(.)\1+")

# Whole-message smalltalk only. "ok so which toilets are offline" and "clear the
# water alerts" are real questions that happen to start with a smalltalk word, so
# anything longer than this falls through to the agent.
_MAX_WORDS = 4
_MAX_CHARS = 30


def _normalize(query: str) -> str:
    """NFKC, lowercase, strip punctuation, collapse whitespace.

    '/help' -> 'help', 'Hi!!!' -> 'hi', 'Thank  you' -> 'thank you'.
    """
    text = unicodedata.normalize("NFKC", query or "").strip().lower()
    text = _PUNCT_RE.sub(" ", text)
    return " ".join(text.split())


def _squash(text: str) -> str:
    """Collapse every repeated character run to a single character.

    Applied to BOTH sides of the comparison: 'hii' -> 'hi' matches 'hi', and
    'hellooo' -> 'helo' matches 'hello' -> 'helo'. Comparing a squashed input
    against a raw word would break 'hello', whose own double-l is legitimate.
    """
    return _RUN_RE.sub(r"\1", text)


# Order matters. "help" precedes "greeting" so "start" keeps routing to help
# rather than being read as a greeting; "reset" precedes "greeting" for the same
# reason. Tuple, not dict, so the order is explicit rather than incidental.
_BUCKETS = (
    ("help", HELP_WORDS),
    ("reset", RESET_WORDS),
    ("greeting", GREETING_WORDS),
    ("thanks", THANKS_WORDS),
    ("bye", BYE_WORDS),
)

_SQUASHED = {kind: frozenset(_squash(_normalize(w)) for w in words)
             for kind, words in _BUCKETS}


def classify_smalltalk(query: str) -> Optional[str]:
    """Return 'help' | 'reset' | 'greeting' | 'thanks' | 'bye', or None.

    None means "this is a real question" - send it to the agent. Matching is on
    the whole message only, and is capped at four words so a question that merely
    opens with a smalltalk word is not swallowed.
    """
    raw = (query or "").strip()
    if not raw:
        return None

    # "?" and "??" are pure punctuation, so _normalize would erase them entirely.
    if set(raw) <= {"?"}:
        return "help"

    norm = _normalize(raw)
    if not norm or len(norm) > _MAX_CHARS or len(norm.split()) > _MAX_WORDS:
        return None

    squashed = _squash(norm)
    for kind, words in _BUCKETS:
        if norm in words or squashed in _SQUASHED[kind]:
            return kind
    return None


def greeting_message() -> str:
    return (
        "Hi - ask me anything about your toilet monitoring data "
        "(status, feedback, trends, cleaners). Type 'help' to see what I cover."
    )


def thanks_message() -> str:
    return "Anytime - ask me anything else about your toilet monitoring data."


def bye_message() -> str:
    return "Goodbye - come back whenever you need a status check."


def reset_message(cleared: bool = True) -> str:
    if cleared:
        return "Cleared this conversation. What would you like to look at?"
    return "There is no saved conversation to clear."


def help_message() -> str:
    return (
        "I answer questions about your toilet monitoring data.\n\n"
        "- **Live status** - which toilets are online/offline, latest readings\n"
        "- **Alerts** - what is in warning or critical right now, and alert history\n"
        "- **Gases** - NH3, H2S, CO2, CH4 by toilet, area or date range\n"
        "- **Water** - tank levels and rapid-drop detection\n"
        "- **Footfall** - visitor counts per toilet\n"
        "- **Cleaners** - rosters, check-ins and daily worker reports\n"
        "- **Feedback** - open complaints and ratings\n"
        "- **Reports** - executive summary, ROI\n\n"
        "Ask about a specific toilet, sensor or device id, or say "
        '"which locations am I assigned to" to see what you can access. '
        "Type 'clear' to start a fresh conversation."
    )
