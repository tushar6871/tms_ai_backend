"""Shared path bootstrap so tests can import from tms_agent/src without installation."""
from __future__ import annotations

import os
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# Prevent accidental DB / OpenAI probing during tests.
os.environ.setdefault("TMS_USE_LLM_ROUTER", "0")
os.environ.setdefault("TMS_USE_LLM_SYNTHESIS", "0")
os.environ.setdefault("TMS_LLM_RETRIEVAL", "0")
os.environ.setdefault("ENABLE_COMPANY_CHAT_AUTH", "0")
os.environ.setdefault("TMS_LOG_CONSOLE_LEVEL", "ERROR")
