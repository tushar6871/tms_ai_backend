# TMS Chatbot — Frontend Integration Guide

How a web/mobile frontend talks to the TMS agent over HTTP.
Source of truth: [src/api.py](src/api.py).

> For how to **render** the reply — Markdown, status colours, the states the UI needs
> a design for — see [FRONTEND_DISPLAY.md](FRONTEND_DISPLAY.md).

- **Base URL (dev):** `http://127.0.0.1:5001`
- **Content type:** `application/json` (except the SSE stream response)
- **Transport:** plain HTTP/JSON + one Server-Sent Events endpoint

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | liveness probe |
| `GET` | `/health/ready` | readiness — `503` while the service is misconfigured (e.g. session memory split across workers) |
| `POST` | `/tmschat` | ask a question, get the full answer in one response |
| `POST` | `/tmschat/stream` | same, but streams progress events (SSE) |
| `POST` | `/tmschat/authorize` | pre-flight check that this user may use company X |
| `POST` | `/tmschat/reset` | clear this user's conversation memory for a session |

---

## 1. Request contract

### Headers

| Header | Required | Meaning |
|---|---|---|
| `Content-Type: application/json` | yes | on every POST |
| `X-User-Id` | yes when `ENABLE_COMPANY_CHAT_AUTH=true` | integer TMS user id. Everything the bot may read is derived from this. |
| `X-User-Role` | no | **advisory / logging only.** The role is always re-read from the database; sending `super_admin` here grants nothing. |
| `X-Request-Id` | no | your own correlation id. Echoed back in the response header and in the `request_id` body field. Generate one per message — it is what support will ask for. |

> **Security note.** There is no authentication on this service. `X-User-Id` is taken at face
> value. The browser must **never** call it directly across the public internet. Call it from the
> TMS backend (server-to-server), and let that backend inject `X-User-Id` from the session it has
> already authenticated. If you do expose it, keep it on a private network and set
> `TMS_CORS_ORIGINS`.

### Body — `POST /tmschat` and `POST /tmschat/stream`

```json
{
  "query": "which toilets are offline right now",
  "company_id": 10,
  "session_id": "8f14e45f-ceea-467a-9a1b-1e1c9a0f0c31"
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `query` | string | yes | The user's question. `message` is accepted as an alias. Max `TMS_MAX_QUERY_CHARS` (default 8000) → `413` if longer. |
| `company_id` | int | yes when company auth is on | Tenant the user is currently viewing. Must match the user's company in the DB, unless they are a platform admin. |
| `session_id` | string | **effectively required** | Your conversation id. Max 200 chars. Omit it and each message is answered with **no memory of the previous one** — see below. |

> ### `session_id` is what makes it a conversation
>
> Conversation memory is keyed on **`(X-User-Id, session_id)`**. If `session_id` is missing, the
> server reads no history and stores none — silently, with a 200 and a perfectly good answer. The
> bot then asks "which location?" on every turn, because from its side every message really is the
> first one.
>
> - Generate **one id per conversation**, not per message. A UUID minted when the chat opens.
> - Send it on **every** message, to `/tmschat` **and** `/tmschat/stream`.
> - Send the **same `X-User-Id`** every time. Both halves of the key must be stable.
> - On "New chat" / "Clear": call `POST /tmschat/reset`, then mint a new id.
>
> **How to check you got it right:** every reply carries `memory: "enabled" | "disabled"`.
> If you ever see `"disabled"` on a real question, memory is off for that message and the
> `warnings` array says so. The server also counts these — `GET /health` → `memory`.
>
> Setting `TMS_REQUIRE_SESSION_ID=1` server-side turns the omission into `400 session_id_required`
> instead of a silently memoryless answer. Worth enabling once the frontend reliably sends one.

The whole body is capped at `TMS_MAX_REQUEST_BYTES` (default 64 KB) → `413`.

---

## 2. `POST /tmschat` — normal request/response

**200 response**

```json
{
  "answer": "3 toilets are currently offline:\n- **Toilet 2** (Zone A) ...",
  "intent": "agent",
  "filters": {},
  "confidence": 0.95,
  "tool_calls": ["latest_status", "query_database"],
  "errors": [],
  "elapsed_ms": 4210.5,
  "session_id": "8f14e45f-...",
  "request_id": "a1b2c3d4e5f6"
}
```

| Field | Type | What the UI should do with it |
|---|---|---|
| `answer` | string | **Render as Markdown.** It contains `**bold**`, bullet lists and newlines. As plain text it looks broken. |
| `intent` | string | `agent` \| `greeting` \| `help` \| `unverified` \| `error`. Use it to tag/style the bubble. `unverified` means the answer failed the grounding check and was replaced with a refusal — do not present it as data. |
| `filters` | object | Filters the agent resolved (toilet, date range…). Optional debug chip. |
| `confidence` | number 0–1 | Optional. `0.0` on suppressed or errored answers. |
| `tool_calls` | string[] | Names of the data tools used. Good for a "how I got this" disclosure. |
| `errors` | string[] | Non-fatal notes. Usually empty. |
| `elapsed_ms` | number | Server-side time. |
| `session_id` | string \| null | Echo of what you sent. |
| `memory` | `"enabled"` \| `"disabled"` | Whether this answer had conversation history behind it. `"disabled"` means no `session_id` was sent — follow-ups will not resolve "this"/"those". Treat it as an integration bug on your side. |
| `warnings` | string[] | Non-fatal integration notes, e.g. the missing `session_id`. Usually empty. |
| `request_id` | string | Show it in the error UI so support can grep the logs. |

Greetings and help (`hi`, `help`, `?`, `what can you do`) short-circuit and return instantly with
`intent: "greeting"` / `"help"` and `confidence: 1.0` — no DB or LLM hop.

**Expect this to be slow.** A real question runs an LLM agent loop plus a grounding pass:
typically **3–15 s**, sometimes more. Set the client timeout to at least **120 s**, show a
progress indicator, and never auto-retry a timeout — the answer may still be in flight, and a
retry costs another LLM run and eats the rate-limit budget.

---

## 3. `POST /tmschat/stream` — SSE, for a responsive UI

Same request body, same auth. The response is `text/event-stream`.

**Only progress is streamed — the answer is not token-streamed.** Grounding runs on the completed
text first, because an answer that fails verification has to be replaced, and a token already
painted on screen cannot be taken back. So you get a live "what it's doing now" line, then the
whole answer at once.

### Event sequence

```
event: status
data: {"stage":"thinking","label":"Working out what you need","request_id":"a1b2c3"}

event: status
data: {"stage":"tool","tool":"latest_status","label":"Checking live device status","request_id":"a1b2c3"}

event: status
data: {"stage":"verifying","label":"Checking the answer against the data","request_id":"a1b2c3"}

event: answer
data: {"answer":"3 toilets are offline...","intent":"agent","confidence":0.95,"tool_calls":["latest_status"],"errors":[],"grounding":{"checked_by":"llm","reason":""},"request_id":"a1b2c3"}

event: done
data: {"request_id":"a1b2c3","elapsed_ms":4210.5,"session_id":"8f14e45f-..."}
```

| Event | Payload | UI handling |
|---|---|---|
| `status` | `{stage, label, tool?}` | Replace the single progress line with `label`. `stage` ∈ `thinking`, `tool`, `verifying`, `rechecking`. |
| `answer` | same shape as `/tmschat`, minus timing | Render the message bubble. Fires exactly once. |
| `error` | `{message}` | Render `message` as the bot's reply — it is already user-safe prose. |
| `done` | `{request_id, elapsed_ms, session_id}` | Close the stream, stop the spinner. |

`rechecking` means the first answer failed grounding and is being redone — worth surfacing
("re-checking against the database") rather than hiding, because it adds several seconds.

**Use `fetch` + `ReadableStream`, not `EventSource`.** `EventSource` cannot send a POST body or
custom headers, and this endpoint requires both.

---

## 4. `POST /tmschat/authorize` — pre-flight

Call it once when the chat panel opens, and again when the user switches tenant, so you can hide
or disable the composer instead of failing on the first message.

```json
{ "company_id": 10 }
```

- **200** → `{"authorized": true, "request_id": "..."}`
- **403** → `{"authorized": false, "answer": "You are not authorized to use this chatbot.", "error": "company_auth_denied"}`

---

## 5. `POST /tmschat/reset` — clear conversation memory

```json
{ "session_id": "8f14e45f-..." }
```

`X-User-Id` is **required** here even when company auth is off — memory is keyed to
`(user_id, session_id)`, so a caller can only clear their own history; a guessed session id gets
them nothing.

- **200** → `{"ok": true, "session_id": "...", "cleared": true, "request_id": "..."}`
  (`cleared: false` just means there was nothing stored.)

Call it on "New chat" **and** on logout.

---

## 6. `GET /health`

```json
{ "ok": true, "service": "tms-agent-api",
  "sessions": {"backend":"redis","shared":true,"sessions":12,"ttl_sec":3600,"max_turns":15},
  "degraded": [] }
```

No auth. Use it for uptime checks, not for per-message gating.

`ok` reflects liveness only. `degraded` lists misconfigurations the service survives but
should not run under — each entry names the problem and its fix. The one to watch for is
`session_history_not_shared`: more than one worker over an in-process session store, which
makes conversation history appear and disappear depending on which worker answers. If
follow-up questions lose context in production, look here first.

---

## 7. Sessions and conversation memory

The server keeps the last `TMS_SESSION_MAX_TURNS` (default 15) turns per
`(user_id, session_id)` and replays them, so follow-ups like *"and last week?"* work.

Frontend rules:

1. Generate a `session_id` (`crypto.randomUUID()`) when a chat is opened; keep it in component
   state or `sessionStorage`.
2. Send the **same** `session_id` on every message in that conversation.
3. New chat → new UUID, and call `/tmschat/reset` on the old one.
4. Logout or user switch → new UUID. Never reuse one across users.
5. Sessions expire server-side after `TMS_SESSION_TTL_SEC` (default 1 h). Expiry is silent — old
   context simply stops being replayed.

**The server never returns the transcript.** Rendering the message list is entirely the
frontend's job; the API only remembers enough to interpret follow-ups.

---

## 8. Error contract

Every error is JSON.

| Status | `error` | Cause | What the UI should do |
|---|---|---|---|
| 400 | `'query' is required` | empty or blank `query` | Guard client-side; disable send on an empty input. |
| 400 | `invalid_user_id` | `X-User-Id` is not an integer | Caller bug. Log it. |
| 400 | `'session_id' is required` | reset without a session id | Caller bug. |
| 401 | `authentication_required` | `X-User-Id` missing | Bounce to login / re-auth. |
| 403 | `company_auth_denied` | `company_id` missing, or not the user's company | Show the `answer` field verbatim; disable the composer. |
| 413 | `query_too_long` | over `TMS_MAX_QUERY_CHARS` | Enforce a character counter in the composer. |
| 413 | `request_too_large` | body over `TMS_MAX_REQUEST_BYTES` | Response includes `max_bytes`. |
| 429 | `rate_limited` | over 20 requests / 60 s **per user id** | Show the `answer` text, disable send for `retry_after_sec`. Do **not** silently retry. |
| 500 | `agent_failure` | the agent threw | Show `message` plus `request_id`. Offer "try again" as a user action, not an automatic one. |
| 404 / 405 | `not_found` / `method_not_allowed` | wrong path or verb | Caller bug. |

Two body shapes exist — always read them in this order:

```js
const text = body.answer ?? body.message ?? body.error ?? "Something went wrong.";
```

`403` and `429` carry the user-facing prose in `answer`; `413` and `500` carry it in `message`.

**Never surface a raw stack trace or SQL** — the server deliberately sends none, so anything
technical you display came from your own code.

---

## 9. Reference client (TypeScript)

```ts
export interface ChatResponse {
  answer: string;
  intent: "agent" | "greeting" | "help" | "unverified" | "error" | string;
  filters: Record<string, unknown>;
  confidence: number | null;
  tool_calls: string[];
  errors: string[];
  elapsed_ms?: number;
  session_id: string | null;
  request_id: string;
}

const BASE = import.meta.env.VITE_TMS_CHAT_URL ?? "/api/chat"; // proxy via your backend

function headers(userId: number, requestId = crypto.randomUUID().slice(0, 12)) {
  return {
    "Content-Type": "application/json",
    "X-User-Id": String(userId),
    "X-Request-Id": requestId,
  };
}

export async function ask(
  query: string,
  opts: { userId: number; companyId: number; sessionId: string },
): Promise<ChatResponse> {
  const res = await fetch(`${BASE}/tmschat`, {
    method: "POST",
    headers: headers(opts.userId),
    body: JSON.stringify({
      query,
      company_id: opts.companyId,
      session_id: opts.sessionId,
    }),
  });

  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(body.answer ?? body.message ?? body.error ?? "Chat failed");
    Object.assign(err, { status: res.status, code: body.error, requestId: body.request_id });
    throw err;
  }
  return body as ChatResponse;
}
```

### Streaming version

```ts
export async function askStream(
  query: string,
  opts: { userId: number; companyId: number; sessionId: string; signal?: AbortSignal },
  on: {
    status: (s: { stage: string; label: string; tool?: string }) => void;
    answer: (a: ChatResponse) => void;
    error: (message: string) => void;
    done: () => void;
  },
) {
  const res = await fetch(`${BASE}/tmschat/stream`, {
    method: "POST",
    headers: headers(opts.userId),
    body: JSON.stringify({
      query,
      company_id: opts.companyId,
      session_id: opts.sessionId,
    }),
    signal: opts.signal,
  });

  // Auth and rate-limit failures come back as ordinary JSON, not as a stream.
  if (!res.ok || !res.body) {
    const body = await res.json().catch(() => ({}));
    on.error(body.answer ?? body.message ?? body.error ?? "Chat failed");
    return on.done();
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;

    // SSE frames are separated by a blank line.
    let split: number;
    while ((split = buf.indexOf("\n\n")) !== -1) {
      const frame = buf.slice(0, split);
      buf = buf.slice(split + 2);

      let event = "message";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (!data) continue;

      const payload = JSON.parse(data);
      if (event === "status") on.status(payload);
      else if (event === "answer") on.answer(payload);
      else if (event === "error") on.error(payload.message);
      else if (event === "done") on.done();
    }
  }
}
```

---

## 10. Frontend checklist

- [ ] Proxy through your own backend; never ship `X-User-Id` from browser code.
- [ ] One `session_id` per conversation; `/tmschat/reset` on new-chat and on logout.
- [ ] Render `answer` as **Markdown**.
- [ ] Client timeout ≥ 120 s, with a visible progress state (use `/tmschat/stream` for a good one).
- [ ] Read errors as `answer ?? message ?? error`, and show `request_id` on failures.
- [ ] Handle `429` by disabling send for `retry_after_sec` — no automatic retries.
- [ ] Call `/tmschat/authorize` when the panel opens and when the tenant changes.
- [ ] Send `company_id` on every message — it is required whenever company auth is on.
- [ ] Enforce the 8000-character limit in the composer.
- [ ] Treat `intent: "unverified"` as "no reliable answer", not as data.
- [ ] Add the frontend origin to `TMS_CORS_ORIGINS` if the browser does call the service directly.

---

## 11. Server settings that change the contract

| Env var | Default | Effect on the frontend |
|---|---|---|
| `ENABLE_COMPANY_CHAT_AUTH` | `true` | When true, `X-User-Id` and `company_id` are mandatory. |
| `TMS_CORS_ORIGINS` | `*` | Comma-separated allow-list. Set it before exposing the service. |
| `TMS_RATE_LIMIT_REQUESTS` / `TMS_RATE_LIMIT_WINDOW_SEC` | `20` / `60` | Per-user budget before `429`. |
| `TMS_MAX_QUERY_CHARS` | `8000` | Composer character cap. |
| `TMS_MAX_REQUEST_BYTES` | `65536` | Whole-body cap. |
| `TMS_SESSION_TTL_SEC` | `3600` | How long follow-ups keep working. |
| `TMS_SESSION_MAX_TURNS` | `15` | Turns of memory replayed. |
| `TMS_API_PORT` | `5001` | Dev port. |
