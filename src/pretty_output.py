"""Terminal-friendly rendering for chat replies (Rich: markdown, panels, soft wrap)."""

from __future__ import annotations

import os
import re
import shutil
from typing import Optional

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.theme import Theme


_THEME = Theme(
    {
        "markdown.paragraph": "default",
        "markdown.text": "default",
        "markdown.item.bullet": "cyan",
        "markdown.item.number": "cyan",
        "markdown.h1": "bold bright_cyan",
        "markdown.h2": "bold cyan",
        "markdown.h3": "bold white",
        "markdown.code": "bright_white on color(236)",
        "markdown.code_block": "bright_white on color(236)",
        "markdown.block_quote": "dim italic",
        "markdown.link": "bright_blue underline",
        "markdown.strong": "bold bright_white",
    }
)

def _terminal_width() -> int:
    try:
        c = shutil.get_terminal_size().columns
        return c if c >= 40 else 80
    except OSError:
        return 100


def _make_console() -> Console:
    """Fresh width each call — import-time size can be wrong in PowerShell / resized windows.

    soft_wrap is False so Rich performs proper word wrapping inside the fixed-width
    panel; with soft_wrap=True long bullet lines get clipped at the panel border.
    """
    return Console(theme=_THEME, highlight=False, soft_wrap=False, width=_terminal_width())


def _normalize_for_markdown(text: str) -> str:
    """Turn common plain fallback lines into nicer Markdown."""
    lines = text.splitlines()
    out: list[str] = []
    for line in lines:
        s = line.rstrip()
        # "Overview: ..." -> bold label
        if s.startswith("Overview:"):
            rest = s[len("Overview:") :].strip()
            out.append(f"**Overview:** {rest}")
            continue
        # "Water alerts: a; b" -> bullet list if semicolons
        if s.startswith("Water alerts:") and ";" in s:
            head, rest = s.split(":", 1)
            parts = [p.strip() for p in rest.split(";") if p.strip()]
            out.append(f"**{head.strip()}**")
            for p in parts:
                out.append(f"- {p}")
            continue
        if s.startswith("Gas alerts:") and ";" in s:
            head, rest = s.split(":", 1)
            parts = [p.strip() for p in rest.split(";") if p.strip()]
            out.append(f"**{head.strip()}**")
            for p in parts:
                out.append(f"- {p}")
            continue
        out.append(s)
    return "\n".join(out)


def _looks_like_markdown(text: str) -> bool:
    if re.search(r"^#{1,6}\s", text, re.MULTILINE):
        return True
    if "|" in text and "---" in text:
        return True
    if "**" in text or re.search(r"^\s*[-*]\s", text, re.MULTILINE):
        return True
    return False


def print_tms_response(text: Optional[str], *, title: str = "TMS Assistant") -> None:
    """Print bot reply in a bordered panel with Markdown where useful."""
    if os.getenv("TMS_PLAIN", "").strip().lower() in {"1", "true", "yes"}:
        print((text or "").strip() or "No response generated.")
        return

    raw = (text or "").strip()
    if not raw:
        c = _make_console()
        c.print("[dim]No response generated.[/]")
        return

    body = raw if _looks_like_markdown(raw) else _normalize_for_markdown(raw)
    md = Markdown(body)

    c = _make_console()
    inner = max(36, c.width - 4)
    panel = Panel(
        md,
        title=f"[bold bright_cyan]{title}[/]",
        border_style="bright_blue",
        padding=(0, 1),
        subtitle="[dim]TMS data[/]",
        width=inner,
    )
    c.print()
    c.print(panel)
    c.print()
