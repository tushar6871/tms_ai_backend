"""Grounding checks: an answer must trace back to tool output."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from grounding import Verdict, deterministic_check, llm_check


class TestDeterministicCheck(unittest.TestCase):
    def test_data_answer_without_tool_calls_is_rejected(self):
        v = deterministic_check(
            "NH3 is 39.4 ppm at Toilet 2.",
            evidence="",
            tool_calls=[],
            is_data_question=True,
        )
        self.assertFalse(v.grounded)
        self.assertIn("no tool", v.reason)

    def test_empty_answer_rejected(self):
        v = deterministic_check("", "some evidence", tool_calls=["x"], is_data_question=True)
        self.assertFalse(v.grounded)

    def test_numbers_present_in_evidence_pass_clean(self):
        v = deterministic_check(
            "Average NH3 was 39.41 ppm over 33046 readings.",
            evidence='{"avg_nh3": 39.41, "n": 33046}',
            tool_calls=["query_database"],
            is_data_question=True,
        )
        self.assertTrue(v.grounded)
        self.assertEqual(list(v.unsupported), [])

    def test_invented_number_is_flagged_as_unsupported(self):
        v = deterministic_check(
            "Average NH3 was 77.7 ppm.",
            evidence='{"avg_nh3": 39.41}',
            tool_calls=["query_database"],
            is_data_question=True,
        )
        # deterministic layer reports, it does not veto (derived values are legal)
        self.assertIn("77.7", list(v.unsupported))

    def test_non_data_answer_needs_no_tools(self):
        v = deterministic_check(
            "I only cover toilet monitoring topics.",
            evidence="",
            tool_calls=[],
            is_data_question=False,
        )
        self.assertTrue(v.grounded)

    def test_trivial_numbers_ignored(self):
        v = deterministic_check(
            "There are 2 areas.",
            evidence='{"areas": ["a", "b"]}',
            tool_calls=["my_access"],
            is_data_question=True,
        )
        self.assertEqual(list(v.unsupported), [])


class _Reply:
    def __init__(self, content):
        self.content = content


class TestLlmCheck(unittest.TestCase):
    def _run(self, content):
        with patch("langchain_openai.ChatOpenAI") as mock_model:
            mock_model.return_value.invoke.return_value = _Reply(content)
            with patch("grounding.get_settings") as gs:
                gs.return_value.openai_api_key = "k"
                gs.return_value.tms_verifier_model = "gpt-4o-mini"
                gs.return_value.tms_verifier_evidence_chars = 20000
                return llm_check("q", "a", "evidence")

    def test_grounded_verdict_parsed(self):
        v = self._run('{"grounded": true, "reason": "ok", "unsupported": []}')
        self.assertTrue(v.grounded)
        self.assertEqual(v.checked_by, "llm")

    def test_ungrounded_verdict_parsed(self):
        v = self._run('{"grounded": false, "reason": "invented", "unsupported": ["77.7"]}')
        self.assertFalse(v.grounded)
        self.assertIn("77.7", list(v.unsupported))

    def test_fenced_json_parsed(self):
        v = self._run('```json\n{"grounded": false, "reason": "x"}\n```')
        self.assertFalse(v.grounded)

    def test_unparseable_reply_does_not_fail_the_answer(self):
        v = self._run("I think it looks fine honestly")
        self.assertTrue(v.grounded)

    def test_missing_api_key_skips_verification(self):
        with patch("grounding.get_settings") as gs:
            gs.return_value.openai_api_key = ""
            v = llm_check("q", "a", "e")
        self.assertTrue(v.grounded)

    def test_verifier_exception_does_not_fail_the_answer(self):
        with patch("grounding.get_settings") as gs:
            gs.return_value.openai_api_key = "k"
            gs.return_value.tms_verifier_model = "gpt-4o-mini"
            gs.return_value.tms_verifier_evidence_chars = 100
            with patch("langchain_openai.ChatOpenAI", side_effect=RuntimeError("boom")):
                v = llm_check("q", "a", "e")
        self.assertTrue(v.grounded)


if __name__ == "__main__":
    unittest.main()
