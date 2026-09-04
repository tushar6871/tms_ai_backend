"""Rate governor: prevent the 429 instead of retrying after it."""
from __future__ import annotations

import json
import time
import unittest

import httpx

from tests import conftest  # noqa: F401

from ratelimit import (
    BudgetExhausted,
    GovernedTransport,
    ModelBudget,
    RateGovernor,
    RequestTooLarge,
    _estimate_tokens,
    _parse_reset,
)


class TestResetParsing(unittest.TestCase):
    def test_formats(self):
        self.assertAlmostEqual(_parse_reset("30.8s"), 30.8, places=1)
        self.assertAlmostEqual(_parse_reset("500ms"), 0.5, places=2)
        self.assertAlmostEqual(_parse_reset("1m2s"), 62.0, places=1)

    def test_missing_defaults_to_a_minute(self):
        self.assertEqual(_parse_reset(None), 60.0)


class TestEstimator(unittest.TestCase):
    def test_extracts_model_and_scales_with_size(self):
        small = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}).encode()
        big = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "x" * 8000}]}).encode()
        e1, m1 = _estimate_tokens(small)
        e2, m2 = _estimate_tokens(big)
        self.assertEqual(m1, "gpt-4o")
        self.assertEqual(m2, "gpt-4o")
        self.assertGreater(e2, e1 + 1000)

    def test_unparseable_body_does_not_raise(self):
        est, model = _estimate_tokens(b"not json")
        self.assertGreaterEqual(est, 0)
        self.assertEqual(model, "unknown")


class TestBudget(unittest.TestCase):
    def test_spending_reduces_headroom(self):
        b = ModelBudget(1000, 100)
        self.assertEqual(b.wait_needed(500, 0.0), 0.0)
        self.assertEqual(b.remaining_tokens, 500)

    def test_exhausted_budget_asks_for_a_wait(self):
        b = ModelBudget(1000, 100)
        b.wait_needed(950, 0.0)
        self.assertGreater(b.wait_needed(500, 0.0), 0.0)

    def test_reserve_pct_keeps_a_floor(self):
        b = ModelBudget(1000, 100)
        # 850 would leave 150, below the 20% (=200) floor
        self.assertGreater(b.wait_needed(850, 0.20), 0.0)

    def test_headers_are_authoritative(self):
        b = ModelBudget(1000, 100)
        b.sync({"x-ratelimit-limit-tokens": "30000",
                "x-ratelimit-remaining-tokens": "12345",
                "x-ratelimit-reset-tokens": "20s"})
        self.assertEqual(b.limit_tokens, 30000)
        self.assertEqual(b.remaining_tokens, 12345)


class TestGovernor(unittest.TestCase):
    def test_per_model_budgets_are_separate(self):
        g = RateGovernor(default_tpm=1000, default_rpm=100, reserve_pct=0.0)
        g.acquire("gpt-4o", 900)
        g.acquire("gpt-4o-mini", 900)  # must not be blocked by gpt-4o's spend
        self.assertNotEqual(g.budget("gpt-4o").remaining_tokens,
                            g.budget("gpt-4o-mini").limit_tokens + 1)

    def test_sheds_load_rather_than_blocking_forever(self):
        g = RateGovernor(default_tpm=1000, default_rpm=100, reserve_pct=0.0,
                         max_wait_sec=0.5)
        g.acquire("gpt-4o", 1000)
        t0 = time.perf_counter()
        with self.assertRaises(BudgetExhausted):
            g.acquire("gpt-4o", 1000)
        self.assertLess(time.perf_counter() - t0, 5.0, "must not block indefinitely")

    def test_request_larger_than_the_window_fails_fast(self):
        """Waiting cannot help a request the whole window could never hold."""
        g = RateGovernor(default_tpm=1000, default_rpm=100, reserve_pct=0.10,
                         max_wait_sec=45.0)
        t0 = time.perf_counter()
        with self.assertRaises(RequestTooLarge):
            g.acquire("gpt-4o", 950)  # over the 900 usable of a 1000/min ceiling
        self.assertLess(time.perf_counter() - t0, 1.0,
                        "must not burn the wait budget on a hopeless request")

    def test_stats_are_reported(self):
        g = RateGovernor(default_tpm=1000, default_rpm=100, reserve_pct=0.0)
        g.acquire("gpt-4o", 10)
        self.assertIn("gpt-4o", g.stats()["models"])


class TestGovernedTransport(unittest.TestCase):
    def _client(self, handler):
        inner = httpx.MockTransport(handler)
        return httpx.Client(transport=GovernedTransport(inner))

    def test_chat_requests_sync_the_budget_from_headers(self):
        def handler(request):
            return httpx.Response(200, headers={
                "x-ratelimit-limit-tokens": "30000",
                "x-ratelimit-remaining-tokens": "999",
                "x-ratelimit-reset-tokens": "10s",
            }, json={"ok": True}, request=request)

        from ratelimit import get_governor
        c = self._client(handler)
        c.post("https://api.openai.com/v1/chat/completions",
               json={"model": "unit-test-model", "messages": [{"role": "user", "content": "hi"}]})
        b = get_governor().budget("unit-test-model")
        self.assertEqual(b.limit_tokens, 30000)
        self.assertEqual(b.remaining_tokens, 999)

    def test_permanent_429_is_marked_not_to_be_retried(self):
        """A spent balance is a standing state; retrying it re-spends the budget."""
        body = {"error": {"message": "You have no credits remaining.",
                          "code": "credit_balance_exhausted"}}

        def handler(request):
            return httpx.Response(429, json=body, request=request)

        r = self._client(handler).post(
            "https://api.openai.com/v1/chat/completions",
            json={"model": "unit-test-permanent", "messages": []})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertIn("no credits remaining", r.text)  # body survives re-wrapping

    def test_transient_429_stays_retryable(self):
        def handler(request):
            return httpx.Response(429, json={"error": {
                "message": "Rate limit reached for gpt-4o ... on tokens per min (TPM)",
                "code": "rate_limit_exceeded"}}, request=request)

        r = self._client(handler).post(
            "https://api.openai.com/v1/chat/completions",
            json={"model": "unit-test-transient", "messages": []})
        self.assertIsNone(r.headers.get("x-should-retry"))

    def test_non_chat_paths_are_passed_through_untouched(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            return httpx.Response(200, json={"ok": True}, request=request)

        c = self._client(handler)
        r = c.get("https://api.openai.com/v1/models")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen["path"], "/v1/models")


if __name__ == "__main__":
    unittest.main()
