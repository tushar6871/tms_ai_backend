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


class RequestTooLarge(BudgetExhausted):
    """Raised when one request cannot fit the per-minute ceiling at all.

    Waiting cannot help: a full window still would not hold it. Rejecting it
    immediately keeps the caller from burning the whole wait budget on a
    request that was never going to be sent.
    """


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

    def usable_ceiling(self, reserve_pct: float) -> float:
        """The largest single request this window can ever hold."""
        with self.lock:
            return self.limit_tokens * (1.0 - reserve_pct)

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
        # A request bigger than the whole window never fits, so waiting for the
        # refill would only sleep out max_wait_sec before failing anyway.
        ceiling = b.usable_ceiling(self.reserve_pct)
        if est_tokens > ceiling:
            self.rejections += 1
            _LOG.warning("rate governor rejected %s: est %d tokens over the "
                         "%d usable of a %d/min ceiling",
                         model, est_tokens, ceiling, b.limit_tokens)
            raise RequestTooLarge(
                f"{model} request needs ~{est_tokens:.0f} tokens but only "
                f"{ceiling:.0f} of the {b.limit_tokens:.0f} tokens/min ceiling "
                f"are usable"
            )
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
                _LOG.warning("rate governor shed %s: %.0fs wait needed exceeds the "
                             "%.0fs TMS_LLM_MAX_WAIT_SEC limit (est %d tokens)",
                             model, waited + need, self.max_wait_sec, est_tokens)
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


# A 429 the SDK must not retry: the condition is a standing account state, not
# a moment of congestion, so every retry is a full-size request spent on a
# certain failure. One question against a spent key cost six of them.
_PERMANENT_429 = (
    "insufficient_quota",
    "credit_balance_exhausted",
    "no credits remaining",
    "exceeded your current quota",
    "billing_hard_limit_reached",
)


class _Replay(httpx.SyncByteStream):
    """Serves an already-read body again, so a response can be re-wrapped."""

    def __init__(self, data: bytes):
        self._data = data

    def __iter__(self):
        yield self._data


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
        if response.status_code == 429:
            response = self._mark_if_permanent(request, response)
        return response

    def _mark_if_permanent(self, request: httpx.Request,
                           response: httpx.Response) -> httpx.Response:
        """Tell the SDK not to retry a 429 that retrying cannot clear.

        ``x-should-retry: false`` is the SDK's own opt-out; without it every
        429 - a spent balance included - is retried ``max_retries`` times, and
        each attempt re-sends the whole prompt against the token budget.
        """
        try:
            raw = b"".join(response.stream)  # type: ignore[arg-type]
            response.close()
            probe = httpx.Response(response.status_code, headers=response.headers,
                                   stream=_Replay(raw), request=request)
            probe.read()
            permanent = any(m in probe.text.lower() for m in _PERMANENT_429)
            headers = httpx.Headers(response.headers)
            if permanent:
                headers["x-should-retry"] = "false"
                _LOG.warning("not retrying a permanent 429 for %s: %s",
                             request.url.path,
                             " ".join(probe.text.split())[:160])
            return httpx.Response(response.status_code, headers=headers,
                                  stream=_Replay(raw), request=request,
                                  extensions=response.extensions)
        except Exception as exc:  # a broken probe must not hide the real 429
            _LOG.debug("429 inspection failed: %s", exc)
            return response

    def close(self) -> None:
        self._inner.close()


def governed_http_client(timeout: float) -> httpx.Client:
    """An httpx client for ChatOpenAI with the governor installed."""
    return httpx.Client(transport=GovernedTransport(), timeout=timeout)
