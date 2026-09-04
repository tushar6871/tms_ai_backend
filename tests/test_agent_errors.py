"""Error classification: the user must be told what actually broke.

The bug these pin: the rate governor runs inside the OpenAI SDK's httpx
transport, and the SDK re-raises anything escaping a transport as
``APIConnectionError("Connection error.")``. Classifying on the outermost
message alone reported a purely local pacing decision - nothing sent, nothing
spent - as "Sorry, I could not process that request: Connection error."
"""
from __future__ import annotations

import unittest

import httpx
from openai import APIConnectionError, APITimeoutError

from tests import conftest  # noqa: F401

from agents.agent import _friendly_agent_error
from ratelimit import BudgetExhausted, RequestTooLarge


def _wrapped(cause: BaseException) -> BaseException:
    """The exception the SDK actually hands back when a transport raises."""
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    try:
        try:
            raise cause
        except BaseException as err:
            raise APIConnectionError(request=request) from err
    except APIConnectionError as wrapper:
        return wrapper


class TestBudgetErrorsSurviveSdkWrapping(unittest.TestCase):
    def test_paced_out_request_is_not_reported_as_a_network_failure(self):
        msg = _friendly_agent_error(
            _wrapped(BudgetExhausted("gpt-4o budget needs 47s more than the 45s wait limit"))
        )
        self.assertIn("capacity", msg.lower())
        self.assertNotIn("connection error", msg.lower())

    def test_oversized_request_asks_for_a_narrower_question(self):
        msg = _friendly_agent_error(
            _wrapped(RequestTooLarge("gpt-4o request needs ~40000 tokens but only 27000 ..."))
        )
        self.assertIn("narrower", msg.lower())

    def test_real_transport_failure_names_the_ai_service(self):
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        msg = _friendly_agent_error(_wrapped(httpx.ConnectError("Connection refused")))
        self.assertIn("api.openai.com", msg)
        # ...and must not be mistaken for the database being down.
        self.assertNotIn("database", msg.lower())
        self.assertIn("time", _friendly_agent_error(
            APITimeoutError(request=request)).lower())


class TestDatabaseErrorsStillClassify(unittest.TestCase):
    def test_mysql_refusal_still_points_at_the_database(self):
        exc = RuntimeError(
            "(2003, \"Can't connect to MySQL server on '10.0.0.1:3306' "
            "([Errno 111] Connection refused)\")"
        )
        self.assertIn("database", _friendly_agent_error(exc).lower())

    def test_connection_limit_is_called_out(self):
        msg = _friendly_agent_error(RuntimeError("1040: Too many connections"))
        self.assertIn("connection limit", msg.lower())


class TestHealthProbe(unittest.TestCase):
    """The startup table must not say "healthy" when no question can be served."""

    def test_probe_failure_is_reported_with_its_reason(self):
        from unittest import mock
        import agents.agent as agent_mod

        with mock.patch.object(agent_mod, "_make_model",
                               side_effect=RuntimeError("insufficient_quota")):
            ok, detail = agent_mod.llm_health()
        self.assertFalse(ok)
        self.assertIn("quota", detail.lower())
        self.assertLessEqual(len(detail), 110)  # fits the status table

    def test_no_key_is_not_a_failure(self):
        """No key is a deliberate offline setup, not a broken one."""
        import dataclasses
        from unittest import mock
        import agents.agent as agent_mod

        keyless = dataclasses.replace(agent_mod.get_settings(), openai_api_key="")
        with mock.patch.object(agent_mod, "get_settings", return_value=keyless):
            ok, detail = agent_mod.llm_health()
        self.assertTrue(ok)
        self.assertIn("offline", detail)


class TestFallbackKeepsTheRootCause(unittest.TestCase):
    def test_generic_wrapper_message_carries_the_cause(self):
        msg = _friendly_agent_error(_wrapped(ValueError("tool registry is empty")))
        self.assertIn("tool registry is empty", msg)


if __name__ == "__main__":
    unittest.main()
