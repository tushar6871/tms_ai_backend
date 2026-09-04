"""Smalltalk classification: greetings, help, thanks, bye and in-band reset.

The bug these pin: matching used to be exact set membership, so "Hii" reached the
LLM (which answered with a generic assistant greeting instead of this product's)
and "clear" tripped the prompt's noise rule ("I didn't catch that").
"""
from __future__ import annotations

import unittest
from tests import conftest  # noqa: F401

from greeting import (
    GREETING_WORDS,
    HELP_WORDS,
    RESET_WORDS,
    bye_message,
    classify_smalltalk,
    greeting_message,
    help_message,
    reset_message,
    thanks_message,
)


class NormalCases(unittest.TestCase):
    """Every seed word must still classify as its own bucket."""

    def test_all_seed_words_round_trip(self):
        for kind, words in (("greeting", GREETING_WORDS), ("help", HELP_WORDS),
                            ("reset", RESET_WORDS)):
            for word in words:
                self.assertEqual(classify_smalltalk(word), kind, f"{word!r}")

    def test_plain_greetings(self):
        for text in ("hi", "hello", "hey", "good morning"):
            self.assertEqual(classify_smalltalk(text), "greeting", text)

    def test_help(self):
        for text in ("help", "/help", "what can you do", "start"):
            self.assertEqual(classify_smalltalk(text), "help", text)

    def test_thanks_and_bye(self):
        self.assertEqual(classify_smalltalk("thanks"), "thanks")
        self.assertEqual(classify_smalltalk("thank you"), "thanks")
        self.assertEqual(classify_smalltalk("bye"), "bye")


class TranscriptRegressions(unittest.TestCase):
    """The exact inputs that misbehaved in the reported session."""

    def test_hii_is_a_greeting(self):
        # Reached the LLM and produced "Hello! How can I assist you today?"
        self.assertEqual(classify_smalltalk("Hii"), "greeting")

    def test_clear_is_a_reset(self):
        # Produced "I didn't catch that. Could you please specify..."
        self.assertEqual(classify_smalltalk("clear"), "reset")


class AbnormalInput(unittest.TestCase):
    def test_empty_and_whitespace(self):
        for text in ("", "   ", "\t\n", None):
            self.assertIsNone(classify_smalltalk(text), repr(text))

    def test_punctuation_only_question_mark(self):
        # "?" is in HELP_WORDS but is pure punctuation, so normalisation alone
        # would erase it to the empty string.
        self.assertEqual(classify_smalltalk("?"), "help")
        self.assertEqual(classify_smalltalk("??"), "help")

    def test_other_punctuation_only_is_not_smalltalk(self):
        for text in ("!!!", "...", "-"):
            self.assertIsNone(classify_smalltalk(text), text)

    def test_keyboard_mash_is_not_smalltalk(self):
        for text in ("asdkjhasd", "qwertyuiop", "zzzz"):
            self.assertIsNone(classify_smalltalk(text), text)

    def test_case_and_trailing_punctuation(self):
        for text in ("HI", "Hi!", "hello.", "  Hello!!!  ", "HELP?"):
            self.assertIsNotNone(classify_smalltalk(text), text)

    def test_repeated_letters(self):
        self.assertEqual(classify_smalltalk("hiii"), "greeting")
        self.assertEqual(classify_smalltalk("hellooo"), "greeting")
        self.assertEqual(classify_smalltalk("heyyy"), "greeting")
        self.assertEqual(classify_smalltalk("thankss"), "thanks")

    def test_unicode_normalisation(self):
        # NFKC folds fullwidth characters onto their ASCII equivalents.
        self.assertEqual(classify_smalltalk("Ｈｉ"), "greeting")  # "Hi"


class MustFallThroughToTheAgent(unittest.TestCase):
    """False positives here would swallow real questions - the worse failure."""

    def test_real_questions(self):
        for text in (
            "which toilets are offline",
            "how many devices are in warning state",
            "give me last 2 weeks alerts at kumbhamela office",
            "status of devices installed at kumbha office",
        ):
            self.assertIsNone(classify_smalltalk(text), text)

    def test_smalltalk_word_that_opens_a_real_question(self):
        for text in (
            "ok so which toilets are offline",
            "clear the water alerts",
            "hi how many sensors are online",
            "help me find toilet 2",
            "start the executive summary",
        ):
            self.assertIsNone(classify_smalltalk(text), text)

    def test_long_message_is_never_smalltalk(self):
        self.assertIsNone(classify_smalltalk("hello " * 10))

    def test_misspelt_domain_word_is_not_smalltalk(self):
        # These must reach the agent, which is instructed to read through typos.
        for text in ("worning", "alret", "snesor", "offlien"):
            self.assertIsNone(classify_smalltalk(text), text)


class Messages(unittest.TestCase):
    def test_messages_are_non_empty_strings(self):
        for fn in (greeting_message, help_message, thanks_message, bye_message):
            self.assertTrue(fn().strip(), fn.__name__)

    def test_reset_message_distinguishes_cleared(self):
        self.assertNotEqual(reset_message(True), reset_message(False))
        self.assertIn("no saved conversation", reset_message(False))


if __name__ == "__main__":
    unittest.main()
