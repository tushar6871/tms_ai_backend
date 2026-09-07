# Issue Report — "The bot forgets the location I already told it"

**Reported symptom**
> Turn 1: *"show me the toilets at Kumbhamela office"* → answered correctly.
> Turn 2: *"which ones are offline?"* (or any follow-up) → the bot asks **"which location?"** again,
> as if turn 1 never happened.

**Status:** root-caused. No code has been changed — this report is for approval before any fix.
**Date:** 2026-09-07 · **Component:** `tms_agent` (Flask API + LangGraph agent)

---

## 1. Short version

The agent's memory *design* is correct and already implemented. The bot is not "forgetting" —
**it is being handed an empty conversation history on every request**, so from the model's point of
view every message really is the first one.

Two conditions in the current deployment cause that, and both are silent:

| # | Condition | Evidence | Severity |
|---|---|---|---|
| **A** | The caller does not send a stable `session_id` | **124 of 218** logged requests carried no session id | **Primary** |
| **B** | `WEB_CONCURRENCY=2` while Redis is unreachable → per-worker memory | `REDIS_URL is set but unreachable … falling back to in-process sessions` in the log | **Secondary / intermittent** |

Condition A makes it fail **100% of the time**. Condition B makes it fail **~50% of the time** even
after A is fixed, which is harder to debug because it looks random.

---

## 2. How memory is supposed to work

```
frontend ──POST /tmschat {query, company_id, session_id} + X-User-Id──▶ api.py
                                                                        │
                                  SESSIONS.history(user_id, session_id) │  ← reads prior turns
                                                                        ▼
                                       main.run_query(..., history=history)
                                                                        │
                              session_memory.history_to_messages(history)│  ← prior turns become
                                                                        ▼     Human/AI messages
                                        agents.agent.run_agent → LLM + tools
                                                                        │
                                  SESSIONS.append(user_id, session_id, q, a)
```

Relevant files:

- [src/api.py:292](src/api.py#L292) — `session_id` is read from the request body
- [src/api.py:323](src/api.py#L323) — history is fetched
- [src/api.py:340](src/api.py#L340) — the turn is stored
- [src/sessions.py:64](src/sessions.py#L64) — store keyed by `(user_id, session_id)`
- [src/session_memory.py:51](src/session_memory.py#L51) — turns → LangChain messages, token-budgeted
- [src/agents/agent.py:178-195](src/agents/agent.py#L178-L195) — the `CONVERSATION CONTEXT` prompt block

The prompt already contains the exact rule this bug violates:

> *"Carry the last subject forward until the user changes it… NEVER ask a clarifying question that
> the conversation already answers."*

The model obeys that rule when the history reaches it. The history is not reaching it.

---

## 3. Root cause A — no `session_id` on the request (primary)

### The code path

```python
# src/sessions.py:64
def history(self, user_id, session_id):
    if not session_id:
        return []          # ← silent empty history

# src/sessions.py:77
def append(self, user_id, session_id, question, answer):
    if not session_id:
        return             # ← silent no-op, nothing is ever stored
```

An empty `session_id` is not an error. The request succeeds, the answer is good, and memory is simply
switched off. **A frontend that never sends a `session_id` is indistinguishable from a working
integration whose bot has amnesia** — which is why this was reported as a model quality problem
rather than an integration problem.

### Evidence from `logs/tms_agent.log`

```
session=-                    124 requests   ← no session id
session=abc-123               52 requests   ← manual curl tests
session=<other test ids>      42 requests
```

Split by endpoint:

| Endpoint | Requests with **no** session id |
|---|---|
| `POST /tmschat` | 36 |
| `POST /tmschat/stream` | **88** |

### Why nobody was warned

[src/api.py:102](src/api.py#L102) has a `_warn_if_stateless()` helper written for exactly this, but:

1. it is called **only from `/tmschat`** ([src/api.py:322](src/api.py#L322)) — **`/tmschat/stream`
   never calls it**, and the stream endpoint is where 88 of the 124 stateless requests came from;
2. it is guarded by a module-global `_NO_SESSION_WARNED`, so it logs **once per process, ever**.
   After that first line scrolls past (or the process restarts), every later stateless request is silent.

Result: `grep "carried no session_id" logs/*` → **0 hits**, despite 124 stateless requests.

### Sub-case: a *new* `session_id` per message

Functionally identical to sending none. If the frontend generates a UUID per **message** instead of
per **conversation**, every lookup is a miss and every write lands in a fresh bucket. Worth checking
explicitly, because it looks correct in a network trace.

### Sub-case: `X-User-Id` drifting

The key is `(user_id, session_id)` — both halves. With `ENABLE_COMPANY_CHAT_AUTH=false`
([.env](.env)) a request with **no** `X-User-Id` falls back to `user_id=1`
([src/api.py:210](src/api.py#L210)). If the frontend sends the real user id on some calls and omits
it on others, the same `session_id` maps to two different buckets and the conversation splits in half.

---

## 4. Root cause B — split memory across gunicorn workers (secondary)

[Dockerfile](Dockerfile) ships:

```dockerfile
ENV WEB_CONCURRENCY=2
```

[.env](.env) points Redis at:

```
REDIS_URL=redis://127.0.0.1:6379/0
```

Inside a container, `127.0.0.1` is the **container**, not the host. Redis is not there, so
`build_session_store()` ([src/sessions.py:184](src/sessions.py#L184)) degrades to an in-process store
— and the log confirms this has already happened in practice:

```
2026-09-04 19:15:23 | WARNING | tms_agent.sessions | REDIS_URL is set but unreachable
  (Error 10061 connecting to 127.0.0.1:6399 …); falling back to in-process sessions.
  Do NOT run more than one worker in this state.
```

With two workers and a per-worker store, turn 1 is remembered by worker A and turn 2 is routed to
worker B, which has never seen the conversation. **The bot forgets roughly every other message**, at
random. This is the failure mode most often misread as "the AI is inconsistent".

The code does detect this — `degraded_conditions()` ([src/api.py:86](src/api.py#L86)) reports it on
`GET /health` under `"degraded"` — but `"ok"` stays `true`, so no monitor fires.

> Note the port mismatch in that log line: the config says **6379**, the error says **6399**.
> Whichever environment produced it had a typo in `REDIS_URL`; worth confirming the live value.

---

## 5. Contributing factors (not the cause, but they widen the window)

| Factor | Where | Effect |
|---|---|---|
| Idle TTL 3600 s | `TMS_SESSION_TTL_SEC` in [.env](.env) | A conversation resumed after >1 h starts cold. Correct behaviour, but it will be reported as the same bug. |
| 15-turn cap | `TMS_SESSION_MAX_TURNS` (default) | Turn 16 drops turn 1. If the location was named only in turn 1, it is gone. |
| 2000-token budget | `TMS_HISTORY_TOKEN_BUDGET` | Older turns are folded into a **questions-only digest** ([src/session_memory.py:89-100](src/session_memory.py#L89-L100)). The subject usually survives; the detail does not. |
| Failed turns are not stored | [src/api.py:340](src/api.py#L340) | A 500 or a rate-limit 429 leaves a hole in the history — the next turn refers to something that was never recorded. |
| Smalltalk short-circuit | [src/api.py:302-319](src/api.py#L302-L319) | `hi`/`ok`/`thanks` are answered without touching history. Intentional (a greeting is not context) and harmless, but those turns are invisible to the model. |

---

## 6. Proposed solution

### 6.1 Fix the integration (owner: frontend / TMS backend) — resolves the reported bug

1. **Generate one `session_id` per conversation**, not per message. A UUID created when the chat
   window opens, held until the user clears the chat or logs out.
2. **Send it on every message**, to both `/tmschat` **and** `/tmschat/stream`.
3. **Send `X-User-Id` on every message**, always the same value for that user.
4. On "New chat" / "Clear", call `POST /tmschat/reset` **and** mint a new `session_id`.

Nothing in the agent needs to change for this. `session_id` is already documented as *recommended*
in [FRONTEND_API.md](FRONTEND_API.md) — it needs to become **required in practice**.

### 6.2 Make the failure loud instead of silent (owner: backend) — ✅ IMPLEMENTED 2026-09-07

All five landed in `src/api.py`. They do **not** fix the bug on their own — 6.1 and 6.3 do that —
they make sure it can never again be invisible.

| # | Change | Status |
|---|---|---|
| B1 | `/tmschat/stream` now runs the stateless check too, via `_note_stateless()` | ✅ done |
| B2 | The one-shot `_NO_SESSION_WARNED` flag is replaced by a warning rate limited to once per `TMS_STATELESS_WARN_INTERVAL_SEC` (default 60 s), plus a running count exposed on `/health` as `memory.requests_without_session_id` | ✅ done |
| B3 | Every reply carries `memory: "enabled"｜"disabled"`, and a `warnings` array when memory was off — on `/tmschat`, on the SSE `answer` event, and on the SSE `done` event | ✅ done |
| B4 | `TMS_REQUIRE_SESSION_ID=1` refuses such a request with `400 session_id_required`. **Off by default**; both chat endpoints honour it | ✅ done |
| B5 | New `GET /health/ready` returns **503** while `degraded` is non-empty. `/health` still returns `ok:true` — restarting the process does not fix a config fault | ✅ done |

Greetings, help and `clear` are deliberately **not** counted as stateless: they neither read nor
write history. Both endpoints agree on this, so the `/health` number means one thing only —
*real questions answered with no memory*.

Tests: the three old tests that asserted the once-per-process behaviour were rewritten, and
coverage added for the repeat-after-interval, the counter, and strict mode.
Full suite: **399 passed, 6 skipped**.

**Deploy note:** default behaviour is unchanged except for the two new response fields and the new
endpoint. `TMS_REQUIRE_SESSION_ID` stays `0` until the frontend is confirmed to send a session id —
switching it on before that would break the chat outright.

### 6.3 Fix the deployment (owner: devops) — resolves the intermittent half

Pick **one**:

- **Option 1 (recommended for production):** point `REDIS_URL` at a reachable Redis
  (`host.docker.internal` or the compose service name — *not* `127.0.0.1` inside a container),
  verify `GET /health` reports `sessions.backend == "redis"`, and keep `WEB_CONCURRENCY=2`.
- **Option 2 (simplest):** set `WEB_CONCURRENCY=1` and scale with `GUNICORN_THREADS` only. The
  in-process store is then the single source of truth. Threads are the right lever here anyway —
  a turn is almost entirely spent waiting on OpenAI and MySQL.

Also confirm the live `REDIS_URL` port (6379 vs the 6399 in the log).

### 6.4 Optional hardening (owner: backend) — only if the problem persists after the above

- Raise `TMS_SESSION_MAX_TURNS` (15 → 30) and `TMS_HISTORY_TOKEN_BUDGET` (2000 → 4000) for long
  troubleshooting conversations. Costs tokens on every turn; measure before adopting.
- Persist the resolved subject (location / toilet) as a small structured "conversation frame"
  alongside the raw turns, so it survives the digest even in a 40-turn chat. Larger change — would
  be proposed separately.

---

## 7. Verification plan

Once 6.1 and 6.3 are in place:

```bash
# 1. Store is shared, service is not degraded
curl -s localhost:5001/health | jq '{backend: .sessions.backend, degraded: .degraded}'
# expect: {"backend": "redis", "degraded": []}

# 2. The exact reported scenario, one stable session id
SID=$(uuidgen)
curl -s -X POST localhost:5001/tmschat -H 'Content-Type: application/json' \
     -H 'X-User-Id: 2' -d "{\"query\":\"toilets at Kumbhamela office\",\"session_id\":\"$SID\"}" | jq -r .answer

curl -s -X POST localhost:5001/tmschat -H 'Content-Type: application/json' \
     -H 'X-User-Id: 2' -d "{\"query\":\"which ones are offline?\",\"session_id\":\"$SID\"}" | jq -r .answer
# PASS: the second answer names Kumbhamela office and does NOT ask which location
```

Repeat step 2 **six times** against the containerised deployment. With two workers and a broken
store, a follow-up fails roughly half the time — a single passing run proves nothing.

Then confirm that real frontend traffic carries a session id:

```bash
grep -o "session=[^ ]*" logs/tms_agent.log | sort | uniq -c | sort -rn | head
# PASS: "session=-" is ~0, and each conversation shows the same id across its turns
```

Automated regression to add (pending approval): two sequential `/tmschat` calls sharing one
`session_id`, asserting the second request receives a non-empty `history` — plus the same test
against `/tmschat/stream`, which has no such coverage today.

---

## 8. Summary

- **Not a model problem.** The prompt, the token-budgeted history and the `(user_id, session_id)`
  store are all correct and already in place.
- **It is a plumbing problem**, in two layers: the caller is not sending a conversation id
  (124/218 requests), and the server-side store is not shared across the two gunicorn workers.
- **Both fail silently by design**, which is why it surfaced as "the AI keeps asking for the
  location" instead of as an integration error.
- The fix is one frontend contract change, one deployment change, and a handful of small API
  changes that turn both silent failures into loud ones.
