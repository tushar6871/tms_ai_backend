"""Client-side rate governor: stay under the OpenAI budget instead of hitting it.

Retries turn a 429 into a delay, but they are reactive - the request is already
rejected and the tokens are already spent. Under concurrency that still surfaced
"The AI service is rate-limited right now" to users.

This governs *before* sending. Every request passes through a transport that:

  1. estimates the request's token cost,
  2. waits if the remaining budget cannot cover it,
  3. syncs the real budget from OpenAI's ``x-ratelimit-*`` response headers.

Because the headers are authoritative, the governor self-corrects: it does not
need to know the account tier, and it tracks per-model budgets separately
(gpt-4o and gpt-4o-mini have very different ceilings).

When the wait needed would exceed ``TMS_LLM_MAX_WAIT_SEC`` the request is
rejected locally with :class:`BudgetExhausted`, so callers can shed load with a
clear message rather than blocking a worker indefinitely.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Dict, Optional

import httpx

from logging_setup import get_logger

_LOG = get_logger("ratelimit")


class BudgetExhausted(RuntimeError):
    """Raised when the wait required exceeds the caller's patience budget."""


def _f(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_reset(raw: Optional[str]) -> float:
    """OpenAI reset values look like '30.8s', '1m2s', '500ms'."""
    if not raw:
        return 60.0
    text = str(raw).strip().lower()
    total, num = 0.0, ""
    for ch in text:
        if ch.isdigit() or ch == ".":
            num += ch
        elif ch == "m" and not text.endswith("ms"):
            total += _f(num, 0) * 60
            num = ""
        elif ch == "s":
            total += _f(num, 0) / (1000.0 if text.endswith("ms") else 1.0)
            num = ""
    if num:
        total += _f(num, 0)
    return max(0.0, total) or 60.0


class ModelBudget:
    """Remaining token/request allowance for one model, learned from headers."""

    def __init__(self, tpm: float, rpm: float):
        self.limit_tokens = tpm
        self.limit_requests = rpm
        self.remaining_tokens = tpm
        self.remaining_requests = rpm
        self.reset_at = time.monotonic()
        self.lock = threading.Lock()

    def _refill_if_window_passed(self, now: float) -> None:
        if now >= self.reset_at:
            self.remaining_tokens = self.limit_tokens
            self.remaining_requests = self.limit_requests
            self.reset_at = now + 60.0

    def wait_needed(self, est_tokens: float, reserve_pct: float) -> float:
        """Seconds to wait before this request fits. 0 = send now."""
        with self.lock:
            now = time.monotonic()
            self._refill_if_window_passed(now)
            floor = self.limit_tokens * reserve_pct
            if self.remaining_tokens - est_tokens >= floor and self.remaining_requests > 1:
                self.remaining_tokens -= est_tokens
                self.remaining_requests -= 1
                return 0.0
            return max(0.0, self.reset_at - now)

    def sync(self, headers) -> None:
        """Adopt the server's view; it is authoritative."""
        with self.lock:
            lim = headers.get("x-ratelimit-limit-tokens")
            rem = headers.get("x-ratelimit-remaining-tokens")
            if lim:
                self.limit_tokens = _f(lim, self.limit_tokens)
            if rem is not None:
                self.remaining_tokens = _f(rem, self.remaining_tokens)
            limr = headers.get("x-ratelimit-limit-requests")
            remr = headers.get("x-ratelimit-remaining-requests")
            if limr:
                self.limit_requests = _f(limr, self.limit_requests)
            if remr is not None:
                self.remaining_requests = _f(remr, self.remaining_requests)
            self.reset_at = time.monotonic() + _parse_reset(
                headers.get("x-ratelimit-reset-tokens")
            )


class RateGovernor:
    """Per-model budgets plus the waiting policy."""

    def __init__(self, default_tpm: float = 30000.0, default_rpm: float = 500.0,
                 reserve_pct: float = 0.10, max_wait_sec: float = 45.0):
        self.default_tpm = default_tpm
        self.default_rpm = default_rpm
        self.reserve_pct = reserve_pct
        self.max_wait_sec = max_wait_sec
        self._models: Dict[str, ModelBudget] = {}
        self._lock = threading.Lock()
        self.waits = 0
        self.wait_seconds = 0.0
        self.rejections = 0

    def budget(self, model: str) -> ModelBudget:
        with self._lock:
            b = self._models.get(model)
            if b is None:
                b = ModelBudget(self.default_tpm, self.default_rpm)
                self._models[model] = b
            return b

    def acquire(self, model: str, est_tokens: float) -> None:
        b = self.budget(model)
        waited = 0.0
        while True:
            need = b.wait_needed(est_tokens, self.reserve_pct)
            if need <= 0:
                if waited:
                    self.waits += 1
                    self.wait_seconds += waited
                    _LOG.info("rate governor paced %s by %.1fs (est %d tokens)",
                              model, waited, est_tokens)
                return
            if waited + need > self.max_wait_sec:
                self.rejections += 1
                raise BudgetExhausted(
                    f"{model} budget needs {need:.0f}s more than the "
                    f"{self.max_wait_sec:.0f}s wait limit"
                )
            time.sleep(min(need, 2.0))
            waited += min(need, 2.0)

    def stats(self) -> dict:
        out = {"waits": self.waits, "wait_seconds": round(self.wait_seconds, 1),
               "rejections": self.rejections, "models": {}}
        for name, b in self._models.items():
            out["models"][name] = {
                "limit_tokens": b.limit_tokens,
                "remaining_tokens": b.remaining_tokens,
            }
        return out


_GOVERNOR: Optional[RateGovernor] = None
_GOV_LOCK = threading.Lock()


def get_governor() -> RateGovernor:
    global _GOVERNOR
    with _GOV_LOCK:
        if _GOVERNOR is None:
            _GOVERNOR = RateGovernor(
                default_tpm=_f(os.getenv("TMS_LLM_TPM"), 30000.0),
                default_rpm=_f(os.getenv("TMS_LLM_RPM"), 500.0),
                reserve_pct=_f(os.getenv("TMS_LLM_RESERVE_PCT"), 0.10),
                max_wait_sec=_f(os.getenv("TMS_LLM_MAX_WAIT_SEC"), 45.0),
            )
        return _GOVERNOR


def _estimate_tokens(body: bytes) -> tuple[float, str]:
    """Rough input-token estimate and the model name, from the request body."""
    try:
        payload = json.loads(body or b"{}")
    except Exception:
        return len(body or b"") / 4.0, "unknown"
    model = str(payload.get("model") or "unknown")
    text_len = 0
    for m in payload.get("messages") or []:
        c = m.get("content")
        text_len += len(c) if isinstance(c, str) else len(json.dumps(c, default=str))
    text_len += len(json.dumps(payload.get("tools") or [], default=str))
    # ~4 chars/token, plus the model's own reply which also counts against TPM.
    return text_len / 4.0 + float(payload.get("max_tokens") or 700), model


class GovernedTransport(httpx.BaseTransport):
    """httpx transport that paces requests and learns the budget from headers."""

    def __init__(self, inner: Optional[httpx.BaseTransport] = None):
        self._inner = inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/chat/completions"):
            return self._inner.handle_request(request)

        gov = get_governor()
        est, model = _estimate_tokens(request.read())
        gov.acquire(model, est)

        response = self._inner.handle_request(request)
        try:
            gov.budget(model).sync(response.headers)
        except Exception as exc:  # never let accounting break a good response
            _LOG.debug("rate header sync failed: %s", exc)
        return response

    def close(self) -> None:
        self._inner.close()


def governed_http_client(timeout: float) -> httpx.Client:
    """An httpx client for ChatOpenAI with the governor installed."""
    return httpx.Client(transport=GovernedTransport(), timeout=timeout)
