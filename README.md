# TMS Agent

LLM chatbot over the Toilet Monitoring System database. A LangGraph tool-calling
agent answers questions about gases, water level, footfall, cleaner activity and
feedback, with every answer constrained to the caller's tenant.

## Setup

```powershell
cd tms_agent
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env      # then fill in OPENAI_API_KEY and DB_PASSWORD
```

## Run

```powershell
# interactive CLI (defaults to user 1 = SUPER_ADMIN)
.\chat.ps1
.\chat.ps1 -UserId 7 -CompanyId 4     # act as a scoped company admin

# one-shot
.\.venv\Scripts\python.exe src\main.py --user-id=1 "how many companies are there"

# HTTP API
.\.venv\Scripts\python.exe src\api.py           # http://127.0.0.1:5001
```

`--role` is advisory only: the role is always re-read from the database, so it
cannot be used to escalate.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests\ -q
```

`tests/test_schema.py` and `tests/test_regressions.py` hit the live database and
skip cleanly when it is unreachable.

## Architecture

```
CLI / API -> main.run_query -> graph -> agents.agent.run_agent
                                          |- scope.resolve_scope   (RBAC from DB)
                                          |- tools (curated + query_database)
                                          `- grounding             (verify answers)
```

| Module | Responsibility |
|---|---|
| `schema.py` | **Single source of truth for the database.** Tenant-boundary rules, blocked/sensitive columns, join fragments, live introspection, drift check. Edit this file and nothing else when the schema changes. |
| `scope.py` | Resolves what a user may see, walking company → location → area → toilet → sensor. |
| `sql_guard.py` | Rewrites model-written SQL so every table becomes a scope-filtered sub-select. |
| `catalog.py` | Resolves names ("toilet 2", a MAC, "zone 2") against the live DB. |
| `grounding.py` | Checks each answer against the tool output that produced it. |
| `sessions.py` | Conversation memory keyed to `(user_id, session_id)`. |

### Device ids are not unique

The same physical unit is reinstalled at other sites over time, and
`gases_data.toilet_id` is NULL for every row, so a reading belongs to whichever
sensor installation was live at its timestamp. All scoping is therefore
`(device_id, installed_at, uninstalled_at)`, never a bare device id.

## Security posture

- Roles come from the database; `X-User-Role` is never trusted.
- An unknown user id resolves to an empty scope, never to admin.
- `password_otp` is unreadable; `users.password` is stripped from every result.
- The DB account is `GRANT SELECT` only.

**The API has no authentication yet.** `X-User-Id` is taken at face value, so
anyone who can reach the port can act as any user. Keep it on a private network
behind the TMS backend until a signed-token scheme is added.

## Operations

- Schema drift is checked at startup and logged (`schema validation ok (N tables)`).
- Conversation memory is in-process: keep `WEB_CONCURRENCY=1` and scale with
  threads until `sessions.py` is moved behind Redis.
- `migrations/001_scale_performance.sql` has **not** been applied; the read-only
  chatbot account cannot run DDL. Until a privileged account applies it, status
  queries scan `gases_data` instead of the `device_latest_reading` snapshot.
