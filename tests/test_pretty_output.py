"""Status colouring in the terminal reply.

State is the one thing a reader scans a toilet report for, and it arrives as a
word inside a Markdown table. Rich renders that table as a single renderable, so
the colour is applied to the rendered segments - which makes "the text must come
out identical" the invariant worth pinning: a highlighter that alters characters
would silently break column alignment.
"""
from __future__ import annotations

import re
import unittest

from rich.console import Console

from tests import conftest  # noqa: F401

import pretty_output as po

ANSWER = """| Toilet | Status | NH3 | CO2 |
|---|---|---|---|
| Toilet1 | Online | ok | warning |
| Z1 T1 | Offline | critical | ok |

4 sensors are online and normal; 1 is offline with critical gas. Z1 T3 is unknown."""


def _render(answer: str, styles: bool) -> str:
    console = Console(theme=po._THEME, highlight=False, width=96,
                      force_terminal=True, color_system="truecolor", record=True)
    original = po._make_console
    po._make_console = lambda: console
    try:
        po.print_tms_response(answer)
    finally:
        po._make_console = original
    return console.export_text(styles=styles)


class TestStatusColouring(unittest.TestCase):
    def test_each_state_gets_its_own_colour(self):
        raw = _render(ANSWER, styles=True)
        seen = {}
        for word in ("Online", "Offline", "ok", "warning", "critical", "unknown"):
            match = re.search(r"(\x1b\[[0-9;]*m)(" + word + r")", raw)
            self.assertIsNotNone(match, f"{word} was not coloured")
            seen[word] = match.group(1)
        # the four that matter most must be visually distinct from one another
        distinct = {seen["Online"], seen["Offline"], seen["warning"], seen["critical"]}
        self.assertEqual(len(distinct), 4, seen)

    def test_the_text_itself_is_untouched(self):
        """Colour must not shift a single column."""
        plain = _render(ANSWER, styles=False)
        original = po._StatusHighlight
        po._StatusHighlight = lambda renderable: renderable   # colouring disabled
        try:
            uncoloured = _render(ANSWER, styles=False)
        finally:
            po._StatusHighlight = original
        self.assertEqual(plain, uncoloured)

    def test_prose_states_are_coloured_too(self):
        """Not every answer is a table; "1 is offline" should read the same way."""
        raw = _render("Everything is normal; one sensor is offline.", styles=True)
        self.assertRegex(raw, r"\x1b\[[0-9;]*m(normal)")
        self.assertRegex(raw, r"\x1b\[[0-9;]*m(offline)")

    def test_plain_mode_stays_plain(self):
        import io
        import os
        from contextlib import redirect_stdout

        os.environ["TMS_PLAIN"] = "1"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                po.print_tms_response(ANSWER)
        finally:
            os.environ.pop("TMS_PLAIN", None)
        self.assertNotIn("\x1b[", buf.getvalue())
        self.assertIn("| Toilet1 | Online | ok | warning |", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
