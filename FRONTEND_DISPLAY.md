# TMS Chatbot — Display Guide

How to **render** what the assistant returns. The wire contract (endpoints, headers,
errors, retries) lives in [FRONTEND_API.md](FRONTEND_API.md) — read that first; this
document only covers what the user should see.

Source of truth for the colours: [src/pretty_output.py](src/pretty_output.py), which is
what the terminal client uses. Match it and the two clients agree.

---

## 1. The answer is Markdown

`answer` is a Markdown string. It routinely contains pipe tables, `**bold**`, bullet
lists and hard newlines. Rendered as plain text it looks broken; rendered as raw HTML it
is an injection risk.

- Use a Markdown renderer with **GFM tables enabled** (`marked`, `markdown-it`,
  `react-markdown` + `remark-gfm`).
- **Sanitise the HTML it produces** (`DOMPurify`, or `rehype-sanitize`). The answer is
  model output containing database values; treat it as untrusted.
- Let tables scroll horizontally on narrow screens — a 6-column status table will not fit
  a phone. Never `white-space: nowrap` the whole bubble.
- Preserve newlines outside tables (`white-space: pre-wrap` on paragraphs).

Do not reword the answer in the client. If a sentence reads badly, that is a prompt issue
to raise — rewriting it here makes the two channels disagree about the same data.

---

## 2. Status vocabulary and colours

The assistant reports state using a fixed vocabulary. These words come from thresholds
computed **server-side, per sensor** — not from the model's own judgement — so they are
safe to key styling off.

| Word(s) in the answer | Meaning | Light theme | Dark theme | Terminal equivalent |
|---|---|---|---|---|
| `critical`, `in alarm`, `breached` | Above the sensor's critical threshold | `#B91C1C` bold | `#F87171` bold | bold bright red |
| `warning` | Above warning, at or below critical | `#B45309` bold | `#FBBF24` bold | bold yellow |
| `offline`, `not reporting` | No reading inside the sensor's offline window | `#DC2626` | `#FCA5A5` | bright red |
| `online` | A reading arrived inside that window | `#15803D` bold | `#4ADE80` bold | bold bright green |
| `ok`, `normal`, `healthy`, `no alerts` | At or below the warning threshold | `#15803D` | `#4ADE80` | green |
| `unknown`, `no data` | No reading exists for that gas | `#6B7280` | `#9CA3AF` | dim grey |

Do not use raw yellow (`#FFDF00`) for warning on a white background — it fails contrast.
The ambers above pass WCAG AA in both themes.

### Colour is never the only signal

About 1 in 12 men has a red/green colour vision deficiency, and critical vs online is
exactly the pair they cannot separate. Always pair the colour with the word or a shape.
The word is already in the text, so the cheapest correct answer is to leave it visible and
simply tint it. If you add badges, give each state its own glyph:

```
🔴 critical    🟡 warning    ⚪ offline    🟢 online    ⚫ unknown
```

For plain-text channels that cannot style anything — WhatsApp, SMS, email digests — use
those markers instead of colour.

---

## 3. Implementation

Mirror of the terminal regex in [src/pretty_output.py](src/pretty_output.py), applied to
the **rendered text nodes only** — never to the Markdown source, or you will corrupt table
pipes and code spans.

```ts
const STATUS = [
  { cls: "st-critical", re: /\b(critical(?:ly)?|in alarm|breach(?:ed|es)?)\b/gi },
  { cls: "st-warning",  re: /\b(warnings?|warn)\b/gi },
  { cls: "st-offline",  re: /\b(offline|not reporting)\b/gi },
  { cls: "st-online",   re: /\b(online)\b/gi },
  { cls: "st-ok",       re: /\b(ok|normal|healthy|no alerts)\b/gi },
  { cls: "st-unknown",  re: /\b(unknown|no data)\b/gi },
];

// Order is for readability only: every pattern is anchored on word boundaries, so
// "offline" can never be matched by the "online" rule.
function tintStatuses(root: HTMLElement) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  while (walker.nextNode()) nodes.push(walker.currentNode as Text);

  for (const node of nodes) {
    const text = node.textContent;
    if (!text || !text.trim()) continue;

    let html = text.replace(/[&<>]/g, (c) =>
      c === "&" ? "&amp;" : c === "<" ? "&lt;" : "&gt;");

    let touched = false;
    for (const { cls, re } of STATUS) {
      html = html.replace(re, (m) => {
        touched = true;
        return '<span class="' + cls + '">' + m + '</span>';
      });
    }
    if (!touched) continue;

    const span = document.createElement("span");
    span.innerHTML = html;   // only our own spans plus escaped text
    node.replaceWith(span);
  }
}
```

```css
:root {
  --st-critical: #B91C1C; --st-warning: #B45309; --st-offline: #DC2626;
  --st-online:   #15803D; --st-ok:      #15803D; --st-unknown: #6B7280;
}
@media (prefers-color-scheme: dark) {
  :root {
    --st-critical: #F87171; --st-warning: #FBBF24; --st-offline: #FCA5A5;
    --st-online:   #4ADE80; --st-ok:      #4ADE80; --st-unknown: #9CA3AF;
  }
}
.st-critical { color: var(--st-critical); font-weight: 600; }
.st-warning  { color: var(--st-warning);  font-weight: 600; }
.st-offline  { color: var(--st-offline); }
.st-online   { color: var(--st-online);   font-weight: 600; }
.st-ok       { color: var(--st-ok); }
.st-unknown  { color: var(--st-unknown); }
```

The invariant the terminal client holds and you should too: **tinting must not add or
remove a single character.** Anything that injects text into a rendered table shifts every
column in it.

---

## 4. Things that are easy to get wrong

**Offline is not warning.** They are different axes. `online`/`offline` is whether the
sensor is reporting at all; `ok`/`warning`/`critical` is what its readings say. A sensor
can be provisioned, offline and critical at the same time. Never merge them into one
badge, and never list "5 offline" under a heading that says "warnings".

**Never recompute severity in the client.** Do not compare a ppm number against a
threshold to pick the colour. Thresholds resolve per sensor (sensor override → tenant
`app_settings` → system default), so the same 30 ppm is a warning on one toilet and fine
on another. The server has already applied the right one; the word in the text is the
verdict.

**Do not infer state from an empty alert list.** "No open alarms" does not mean levels are
normal — a sensor can sit at critical severity with no alarm row. If the answer says there
are no alerts, show exactly that and nothing more.

**Keep omission notices visible.** When a result is too large the answer says how many
rows were left out ("28 of 40 omitted"). Trimming that sentence turns a partial list into
an apparently complete one.

**`intent: "unverified"`** means the answer failed the server's grounding check and was
replaced with a refusal. Render it as a neutral system notice, never as data, and do not
apply status colouring to it.

---

## 5. Conversation memory — the one thing that must be right

**Send a stable `session_id` with every message.** Without it the assistant has no memory:
history comes back empty and nothing is stored, silently. Follow-ups like "what about the
others?", "which one is worse?" or "yes" then fail, and it reads as the model being stupid
when it is the client being stateless.

- One id per conversation, not per message. A UUID created when the chat opens is fine.
- Send the same one on every turn for the life of that chat window.
- Call `POST /tmschat/reset` with it when the user clears the chat.
- History is stored per `(user_id, session_id)`, so a guessed id grants nothing.

If follow-ups lose context in production, check `GET /health` before blaming the model: a
non-empty `degraded` array means the server is running with per-worker memory and history
will come and go at random.

---

## 6. States the UI needs a design for

| State | What the user sees | Notes |
|---|---|---|
| Thinking | Progress indicator | A real question takes **3–15 s**. Use `/tmschat/stream` and show the `status` events if you want detail. |
| Answer | Markdown bubble, statuses tinted | The normal path. |
| `intent: "error"` | The `answer` text as-is | It is already a plain-English sentence naming the cause and the fix. Do not replace it with "Something went wrong". |
| `intent: "unverified"` | Neutral notice | See above. |
| HTTP 429 | "Too many questions — wait a moment" | Per-user rate limit. Do not auto-retry. |
| HTTP 500 | Generic message plus `request_id` | Show the id; support greps the logs by it. |
| Timeout | Keep waiting, or offer cancel | **Never auto-retry** — the answer may still be in flight, and a retry costs another LLM run. |

---

## 7. If you need structured data instead of text

Everything above is presentation over a text answer. If the UI needs to *sort*, *filter*
or *chart* by status — a dashboard rather than a chat — scanning words is the wrong
foundation.

The server already computes this internally per sensor: `severity: {nh3, h2s, co2, ch4,
worst}`, `connectivity_status`, `online_count`, `offline_count`, `warning_count`,
`sensors_with_a_gas_in_warning`. It is simply not exposed on the chat response today. Ask
for it and it can be returned as a structured field alongside `answer`, rather than
reverse-engineered from prose.
