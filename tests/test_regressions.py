"""One test per audited bug. Named by bug id so a failure points at the finding."""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import conftest  # noqa: F401


# --------------------------------------------------------------- BUG-01 ----
class Bug01FailOpenScope(unittest.TestCase):
    """Unknown/invalid users must never resolve to unrestricted."""

    def setUp(self):
        import scope
        scope.clear_scope_cache()
        self.addCleanup(scope.clear_scope_cache)

    def _scope(self, user_id, claimed, rows=None):
        import scope
        with patch("scope.run_query", return_value=rows or []):
            return scope.resolve_scope(user_id, claimed)

    def test_nonexistent_user_claiming_admin_is_denied(self):
        s = self._scope(999999, "admin")
        self.assertFalse(s.unrestricted)
        self.assertTrue(s.is_empty)

    def test_nonexistent_user_claiming_super_admin_is_denied(self):
        self.assertFalse(self._scope(999999, "super_admin").unrestricted)

    def test_zero_and_negative_ids_denied(self):
        for uid in (0, -1):
            self.assertFalse(self._scope(uid, "super_admin").unrestricted)

    def test_claimed_role_cannot_escalate_a_real_user(self):
        import scope
        rows = [{"id": 8, "role": "CLEANER", "company_id": 4}]
        with patch("scope.run_query", side_effect=[rows, [], [], [], []]):
            s = scope.resolve_scope(8, "super_admin")
        self.assertFalse(s.unrestricted)
        self.assertEqual(s.role, "cleaner")

    def test_admin_is_no_longer_an_unrestricted_role(self):
        import scope
        from config import ADMIN_ROLES
        self.assertNotIn("admin", scope.UNRESTRICTED_ROLES)
        self.assertNotIn("admin", ADMIN_ROLES)
        self.assertEqual(scope.UNRESTRICTED_ROLES, frozenset({"super_admin"}))


# --------------------------------------------------------------- BUG-03 ----
class Bug03SessionIsolation(unittest.TestCase):
    """Session memory must be keyed to the owner, not to a guessable id."""

    def setUp(self):
        from sessions import SessionStore
        self.store = SessionStore(max_turns=5, max_sessions=10, ttl_sec=60)

    def test_same_session_id_different_users_are_isolated(self):
        self.store.append(7, "shared", "gas readings for Toilet 2", "…")
        self.assertEqual(self.store.history(12, "shared"), [])
        self.assertEqual(len(self.store.history(7, "shared")), 1)

    def test_reset_only_clears_the_callers_own_session(self):
        self.store.append(7, "shared", "q", "a")
        self.assertFalse(self.store.reset(12, "shared"))      # other user: no-op
        self.assertEqual(len(self.store.history(7, "shared")), 1)
        self.assertTrue(self.store.reset(7, "shared"))        # owner: cleared
        self.assertEqual(self.store.history(7, "shared"), [])

    def test_blank_session_id_is_stateless(self):
        self.store.append(7, "", "q", "a")
        self.assertEqual(self.store.history(7, ""), [])


# --------------------------------------------------------------- BUG-21 ----
class Bug21SessionEviction(unittest.TestCase):
    def test_session_count_is_bounded(self):
        from sessions import SessionStore
        store = SessionStore(max_turns=5, max_sessions=5, ttl_sec=60)
        for i in range(50):
            store.append(i, f"s{i}", "q", "a")
        self.assertLessEqual(store.stats()["sessions"], 5)

    def test_idle_sessions_expire(self):
        from sessions import SessionStore
        store = SessionStore(max_turns=5, max_sessions=100, ttl_sec=0.05)
        store.append(1, "s", "q", "a")
        time.sleep(0.1)
        self.assertEqual(store.history(1, "s"), [])


# --------------------------------------------------------------- BUG-06 ----
class Bug06TransportPolicy(unittest.TestCase):
    def test_timeout_and_retries_are_explicit(self):
        """Both are set deliberately rather than left to the library defaults.

        The retry count was originally pinned above the SDK default on the
        assumption that more retries are safer. Under a tokens-per-minute
        ceiling they are not: every retry re-sends the entire prompt and is
        charged against the same budget that just refused it, so a high count
        deepens the outage it was meant to ride out. The governor now prevents
        the 429 instead, and a permanent one is not retried at all.
        """
        from config import get_settings
        s = get_settings()
        self.assertLessEqual(s.tms_openai_timeout_sec, 600)
        self.assertGreaterEqual(s.tms_openai_max_retries, 1)
        self.assertLessEqual(s.tms_openai_max_retries, 3)

    def test_model_is_built_with_them(self):
        from config import get_settings
        with patch("agents.agent.ChatOpenAI") as mock_model:
            from agents.agent import _make_model
            _make_model()
        kwargs = mock_model.call_args.kwargs
        self.assertEqual(kwargs["timeout"], get_settings().tms_openai_timeout_sec)
        self.assertEqual(kwargs["max_retries"], get_settings().tms_openai_max_retries)


# --------------------------------------------------------------- BUG-11 ----
class Bug11ContextRetention(unittest.TestCase):
    def test_early_subject_survives_many_turns(self):
        from session_memory import history_to_messages
        hist = [("focus on the toilet named Z1 T1", "Noted.")]
        hist += [(f"filler {i}", f"answer {i}") for i in range(12)]
        blob = " ".join(str(m.content) for m in history_to_messages(hist))
        self.assertIn("Z1 T1", blob)

    def test_budget_is_respected(self):
        from session_memory import history_to_messages
        hist = [(f"question {i} " + "x" * 400, "y" * 400) for i in range(40)]
        msgs = history_to_messages(hist, token_budget=300)
        self.assertLess(len(msgs), 40 * 2)


# --------------------------------------------------------------- BUG-16/17 -
class Bug16CacheKeys(unittest.TestCase):
    def test_key_is_stable_not_salted(self):
        from query_cache import _stable_key
        self.assertEqual(_stable_key(("scoped", 7, ("a", "b"))),
                         _stable_key(("scoped", 7, ("a", "b"))))
        self.assertNotEqual(_stable_key(("a",)), _stable_key(("b",)))

    def test_distinct_scopes_get_distinct_keys(self):
        from query_cache import _stable_key
        self.assertNotEqual(_stable_key(("latest", (1, 2))), _stable_key(("latest", (3, 4))))


# --------------------------------------------------------------- BUG-27 ----
class Bug27Help(unittest.TestCase):
    def test_help_is_not_a_greeting(self):
        from greeting import GREETING_WORDS, HELP_WORDS, greeting_message, help_message
        self.assertNotIn("help", GREETING_WORDS)
        self.assertIn("help", HELP_WORDS)
        self.assertNotEqual(help_message(), greeting_message())
        self.assertIn("Gases", help_message())


# --------------------------------------------------------------- BUG-22 ----
class Bug22DeadCode(unittest.TestCase):
    def test_retired_modules_are_gone(self):
        for name in ("openai_retry", "query_scope"):
            with self.assertRaises(ImportError, msg=f"{name} should be retired"):
                __import__(name)



# --------------------------------------------------------------- BUG-29 ----
class Bug29StreamingWithGrounding(unittest.TestCase):
    """Progress may stream; the answer may not until grounding has passed."""

    def setUp(self):
        from api import create_app
        self.client = create_app().test_client()

    def _events(self, raw: str):
        out, event = [], None
        for line in raw.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                import json as _j
                out.append((event, _j.loads(line[6:])))
        return out

    @patch("api.validate_company_chat_access", return_value=(True, None))
    @patch("api._lookup_user_role", return_value="company_admin")
    def test_progress_then_single_answer(self, _r, _v):
        def fake_events(*_a, **_k):
            yield "status", {"stage": "thinking", "label": "Working out what you need"}
            yield "status", {"stage": "tool", "tool": "resolve_name", "label": "Looking up"}
            yield "answer", {"answer": "NH3 is 2.6 ppm.", "tool_calls": ["resolve_name"]}

        with patch("agents.agent.run_agent_events", fake_events):
            resp = self.client.post("/tmschat/stream",
                                    json={"query": "gas for Toilet 2", "company_id": 4},
                                    headers={"X-User-Id": "7"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["Content-Type"])
        events = self._events(resp.get_data(as_text=True))
        kinds = [e for e, _d in events]
        self.assertEqual(kinds.count("answer"), 1, "exactly one answer event")
        self.assertEqual(kinds[-1], "done")
        self.assertLess(kinds.index("status"), kinds.index("answer"),
                        "progress must precede the answer")

    @patch("api.validate_company_chat_access", return_value=(True, None))
    @patch("api._lookup_user_role", return_value="company_admin")
    def test_ungrounded_answer_is_replaced_not_streamed(self, _r, _v):
        """The suppressed text must never appear in the stream."""
        from grounding import UNVERIFIED_MESSAGE

        def fake_events(*_a, **_k):
            yield "status", {"stage": "verifying", "label": "Checking"}
            yield "answer", {"answer": UNVERIFIED_MESSAGE, "intent": "unverified",
                             "tool_calls": []}

        with patch("agents.agent.run_agent_events", fake_events):
            resp = self.client.post("/tmschat/stream",
                                    json={"query": "gas levels", "company_id": 4},
                                    headers={"X-User-Id": "7"})
        body = resp.get_data(as_text=True)
        self.assertIn("could not verify", body)
        self.assertNotIn("ppm", body)

    def test_auth_is_enforced_before_the_stream_opens(self):
        """A rejected request must not receive a 200 event-stream."""
        with patch("api.get_settings") as gs:
            gs.return_value.enable_company_chat_auth = True
            resp = self.client.post("/tmschat/stream", json={"query": "hi"})
        self.assertIn(resp.status_code, (401, 403))
        self.assertNotIn("text/event-stream", resp.headers.get("Content-Type", ""))


# --------------------------------------------------------------- BUG-30 ----
class Bug30KindFilterFallback(unittest.TestCase):
    """A kind-filtered miss must not be reported as absence."""

    _ROWS = [{
        "sensor_id": 11, "device_id": "50:78:7D:1D:2B:D0", "sensor_name": "Toilet 2",
        "sensor_active": b"\x01", "zone": "River Ghat", "ward": "A",
        "sensor_location": "Indriyani river ghat",
        "installed_at": None, "uninstalled_at": None,
        "toilet_id": 8, "toilet_name": "Z1 T2",
        "area_id": 6, "area_name": "River Ghat",
        "location_id": 4, "location_name": "Indriyani river ghat", "city": "Alandi",
        "company_id": 4, "company_name": "Alandi",
    }]

    def _scope(self):
        from scope import DeviceWindow, UserScope
        return UserScope(user_id=7, role="company_admin", sensor_ids=frozenset({11}),
                         windows=(DeviceWindow("50:78:7D:1D:2B:D0", 11),), source="t")

    def test_sensor_name_found_despite_kinds_toilet(self):
        from catalog import resolve_entity
        with patch("catalog.run_query", return_value=self._ROWS):
            r = resolve_entity("Toilet 2", self._scope(), kinds=["toilet"])
        self.assertGreater(r["match_count"], 0, "must fall back across kinds")
        self.assertEqual(r["matches"][0]["kind"], "sensor")
        self.assertIn("note", r)

    def test_genuine_absence_still_reported(self):
        from catalog import resolve_entity
        with patch("catalog.run_query", return_value=self._ROWS):
            r = resolve_entity("Gera Office", self._scope(), kinds=["toilet"])
        self.assertEqual(r["match_count"], 0)
        self.assertIn("reason", r)


# --------------------------------------------------------------- BUG-07/21 --
class RedisSessionStoreTests(unittest.TestCase):
    """Sessions must survive across workers, and still be owner-scoped."""

    def setUp(self):
        from config import get_settings
        from sessions import build_session_store

        self.store = build_session_store(max_turns=5, ttl_sec=60,
                                         redis_url=get_settings().redis_url)
        if self.store.backend != "redis":
            self.skipTest("REDIS_URL not configured or unreachable")
        self.sid = "pytest-regression"
        self.addCleanup(self.store.reset, 7, self.sid)
        self.addCleanup(self.store.reset, 12, self.sid)
        self.store.reset(7, self.sid)
        self.store.reset(12, self.sid)

    def test_backend_is_shared_across_workers(self):
        self.assertTrue(self.store.shared_across_workers)

    def test_a_second_store_instance_sees_the_same_turns(self):
        """Stands in for a second gunicorn worker."""
        from config import get_settings
        from sessions import build_session_store

        self.store.append(7, self.sid, "q1", "a1")
        other_worker = build_session_store(max_turns=5, ttl_sec=60,
                                           redis_url=get_settings().redis_url)
        self.assertEqual(other_worker.history(7, self.sid), [("q1", "a1")])

    def test_isolation_holds_in_redis(self):
        self.store.append(7, self.sid, "secret question", "secret answer")
        self.assertEqual(self.store.history(12, self.sid), [])

    def test_reset_is_owner_scoped_in_redis(self):
        self.store.append(7, self.sid, "q", "a")
        self.assertFalse(self.store.reset(12, self.sid))
        self.assertEqual(len(self.store.history(7, self.sid)), 1)
        self.assertTrue(self.store.reset(7, self.sid))

    def test_turns_are_trimmed(self):
        for i in range(20):
            self.store.append(7, self.sid, f"q{i}", f"a{i}")
        self.assertLessEqual(len(self.store.history(7, self.sid)), 5)

    def test_unreachable_redis_falls_back_instead_of_crashing(self):
        from sessions import build_session_store
        st = build_session_store(redis_url="redis://127.0.0.1:6399/0")
        self.assertEqual(st.backend, "memory")
        self.assertFalse(st.shared_across_workers)


# --------------------------------------------------------------- BUG-31 ----
class Bug31FailedQueryReportedAsNoData(unittest.TestCase):
    """A SQL error must never be presented to the user as "there is no data".

    Live case: "list of all the sensors" produced two Unknown-column errors
    (the model guessed sensor_master.company_id, which does not exist) and the
    assistant replied "there are no sensors currently listed in the database"
    for a database holding 19 sensors.
    """

    FAILED = ('[query_database] {"status": "QUERY_FAILED", "error": '
              '"SQL execution failed: (1054, Unknown column)"}')

    def test_absence_claim_on_failed_query_is_rejected(self):
        from grounding import deterministic_check
        v = deterministic_check(
            "It seems there are no sensors currently listed in the database.",
            self.FAILED, tool_calls=["query_database"], is_data_question=True)
        self.assertFalse(v.grounded)
        self.assertIn("never established", v.reason)

    def test_genuine_empty_result_is_still_allowed(self):
        from grounding import deterministic_check
        v = deterministic_check(
            "There are no sensors matching that filter.",
            '[latest_sensor_status] {"rows": [], "row_count": 0}',
            tool_calls=["latest_sensor_status"], is_data_question=True)
        self.assertTrue(v.grounded, "a real empty result must not be blocked")

    def test_failed_query_with_other_successful_evidence_is_allowed(self):
        from grounding import deterministic_check
        mixed = self.FAILED + '\n[latest_sensor_status] {"rows": [{"device_id": "AA"}]}'
        v = deterministic_check("There are no offline sensors right now.", mixed,
                                tool_calls=["query_database", "latest_sensor_status"],
                                is_data_question=True)
        self.assertTrue(v.grounded)

    def test_error_payload_tells_the_model_it_is_not_empty(self):
        import tools.agent_tools as at
        at._TOOLS_CACHE.clear()
        tools = {t.name: t for t in at.build_tools(7, "COMPANY_ADMIN")}
        out = tools["query_database"].func(
            "SELECT s.device_id FROM sensor_master s JOIN companies c ON s.company_id=c.id")
        self.assertIn("QUERY_FAILED", out)
        self.assertIn("NOT an empty result", out)
        self.assertIn("toilet -> area -> org_locations -> companies", out)

    def test_schema_exposes_foreign_keys_so_joins_are_not_guessed(self):
        import schema
        try:
            compact = schema.describe_schema_compact(refresh=True)
        except Exception as exc:
            self.skipTest(f"database unavailable: {exc}")
        self.assertIn("FOREIGN KEYS", compact)
        self.assertIn("sensor_master.toilet_id -> toilets.id", compact)
        self.assertIn("org_locations.company_id -> companies.id", compact)
        self.assertIn("NO company_id/location_id", compact,
                      "the model must be told sensor_master lacks company_id")


# --------------------------------------------------------------- BUG-32 ----
class Bug32ActiveVersusOnline(unittest.TestCase):
    """"Active" means provisioned; it does not mean reporting.

    Live case: asked for the "active sensor list" the assistant listed sensors
    whose connectivity_status was offline. Told it was wrong, it replied "here is
    a list of active sensors that are currently online" and printed the SAME
    offline sensors - a contradiction inside one message.
    """

    import json as _json
    OFFLINE_EV = "[latest_sensor_status] " + _json.dumps(
        [{"name": "Urinal 1", "connectivity_status": "offline"},
         {"name": "Urinal 2", "connectivity_status": "offline"}])
    MIXED_EV = "[latest_sensor_status] " + _json.dumps(
        [{"name": "Urinal 1", "connectivity_status": "online"},
         {"name": "Urinal 2", "connectivity_status": "offline"}])

    def _check(self, answer, evidence=None):
        from grounding import deterministic_check
        return deterministic_check(answer, evidence or self.OFFLINE_EV,
                                   tool_calls=["latest_sensor_status"],
                                   is_data_question=True)

    def test_claiming_online_over_offline_rows_is_blocked(self):
        v = self._check("Here is a list of active sensors that are currently online: "
                        "Urinal 1, Urinal 2")
        self.assertFalse(v.grounded)
        self.assertIn("connectivity_status=offline", v.reason)

    def test_honest_negation_is_allowed(self):
        """Regression on the fix itself: "no sensors are currently online" is true."""
        for answer in (
            "There are 9 provisioned sensors but no sensors are currently online.",
            "0 sensors are currently online; newest reading is 205 minutes old.",
            "None of the sensors are online right now.",
            "All 9 sensors are provisioned but offline.",
        ):
            self.assertTrue(self._check(answer).grounded, answer)

    def test_genuine_online_sensor_is_allowed(self):
        self.assertTrue(self._check("Urinal 1 is currently online.",
                                    self.MIXED_EV).grounded)

    def test_status_summary_reports_both_counts(self):
        from tools.tool_output import summarize_sensor_status
        rows = [{"name": "a", "sensor_active": 1, "connectivity_status": "offline",
                 "minutes_since_last_reading": 205},
                {"name": "b", "sensor_active": 1, "connectivity_status": "online",
                 "minutes_since_last_reading": 2}]
        out = summarize_sensor_status(rows)
        self.assertEqual(out["provisioned_count"], 2)
        self.assertEqual(out["online_count"], 1)
        self.assertEqual(out["offline_count"], 1)
        self.assertEqual(out["newest_reading_minutes_ago"], 2)
        self.assertIn("provisioned and offline", out["note"])

    def test_status_summary_fits_the_output_cap(self):
        """35 columns x 9 sensors overflowed the cap, so a 9-item list was
        reported as "too long to display"."""
        import json
        from config import get_settings
        from tools.tool_output import summarize_sensor_status
        rows = [{"sensor_id": i, "device_id": f"AA:{i:02d}", "name": f"S{i}",
                 "location": "Site", "zone": "Z", "ward": "W", "sensor_active": 1,
                 "connectivity_status": "offline", "minutes_since_last_reading": 200,
                 "created_at": "2026-08-20 10:00:00", "nh3": 1.0, "h2s": 2.0,
                 "co2": 300.0, "ch4": 3.0, "water_tank_pct": 70, "person_count": 5}
                for i in range(9)]
        size = len(json.dumps(summarize_sensor_status(rows), default=str))
        self.assertLess(size, get_settings().tms_tool_output_max_chars)


# --------------------------------------------------------------- BUG-33 ----
class Bug33DotenvBomOrphansTheFirstVariable(unittest.TestCase):
    """A BOM in .env made the first variable unreadable, and nothing said so.

    Notepad and Windows PowerShell 5.1 save UTF-8 with a BOM. dotenv read as
    plain utf-8 then names the first variable with the BOM still attached, so
    OPENAI_API_KEY is simply absent and a stale value from the machine
    environment takes over. A freshly pasted, funded key kept failing with the
    previous key's billing error, and the app reported a billing problem
    because from where it stood that is exactly what it saw.
    """

    BOM = b'\xef' + b'\xbb' + b'\xbf'

    def _write(self, body, bom):
        import tempfile

        path = Path(tempfile.mkdtemp()) / ".env"
        raw = body.encode("utf-8")
        path.write_bytes(self.BOM + raw if bom else raw)
        return str(path)

    def test_bom_no_longer_hides_the_first_variable(self):
        from dotenv import dotenv_values

        path = self._write("OPENAI_API_KEY=sk-test-123\n"
                           "OPENAI_MODEL=gpt-4o-mini\n", bom=True)
        # what the bug looked like...
        self.assertNotIn("OPENAI_API_KEY", dotenv_values(path, encoding="utf-8"))
        # ...and utf-8-sig, which config.py now uses, is the fix.
        self.assertEqual(dotenv_values(path, encoding="utf-8-sig")["OPENAI_API_KEY"],
                         "sk-test-123")

    def test_config_loads_env_with_utf8_sig(self):
        src = Path(__file__).resolve().parent.parent / "src" / "config.py"
        self.assertIn('encoding="utf-8-sig"', src.read_text(encoding="utf-8"))


# --------------------------------------------------------------- BUG-34 ----
class Bug34TruncationHandedTheModelAFragment(unittest.TestCase):
    """Over-cap tool output was sliced mid-row, so "show me all" never could.

    cap_json used to replace the payload with a raw slice of its own JSON text.
    The model got a fragment cut off inside a row: it reported the few rows it
    could still parse, guessed at the count of the rest ("3 more omitted", then
    "5 more" for the same nine sensors), and when the user asked for all of them
    it called the tool again and again until the graph hit its recursion limit.
    Nine sensors were enough to trigger it - 6426 chars against a 6000 cap.
    """

    def test_rows_are_shed_whole_and_counted(self):
        import json
        from tools.tool_output import cap_json

        payload = {"sensors": [{"id": i, "blurb": "y" * 120} for i in range(40)]}
        out = json.loads(cap_json(payload, max_chars=3000))
        self.assertLessEqual(len(json.dumps(out)), 3200)
        self.assertEqual(out["rows_total"], 40)
        self.assertEqual(out["rows_shown"] + out["rows_omitted"], 40)
        # every surviving row is whole, not a fragment
        for row in out["sensors"]:
            self.assertEqual(set(row), {"id", "blurb"})
            self.assertEqual(len(row["blurb"]), 120)
        self.assertIn("omitted", out["note"])

    def test_payload_that_fits_is_untouched(self):
        import json
        from tools.tool_output import cap_json

        payload = {"sensors": [{"id": 1}], "n": 1}
        self.assertEqual(json.loads(cap_json(payload, max_chars=5000)), payload)

    def test_cap_holds_a_small_fleet_whole(self):
        """The default must fit the smallest realistic "everything" answer."""
        from config import get_settings

        self.assertGreaterEqual(get_settings().tms_tool_output_max_chars, 10000)

    def test_recursion_limit_is_explained_not_dumped(self):
        from agents.agent import _friendly_agent_error

        msg = _friendly_agent_error(RuntimeError(
            "Recursion limit of 13 reached without hitting a stop condition. "
            "You can increase the limit by setting the `recursion_limit` config key."))
        self.assertIn("narrower", msg.lower())
        self.assertNotIn("recursion_limit", msg)


# --------------------------------------------------------------- BUG-35 ----
class Bug35CountsAttachedToTheWrongLabel(unittest.TestCase):
    """"5 online, 4 offline" under a table showing 4 online and 5 offline.

    The tools compute these counts and put them in the payload; the model only
    copies them, and that is where it slipped. Every number in the sentence
    appears in the evidence, so the number spot-check passed it - what was wrong
    was which label each number was attached to. The check must be narrow: a
    scoped answer legitimately reports a count smaller than the fleet total.
    """

    EVIDENCE = ('[latest_sensor_status] {"sensor_count": 9, "online_count": 4, '
                '"offline_count": 5, "sensors": []}')

    def _check(self, answer):
        from grounding import _miscounted_connectivity

        return _miscounted_connectivity(answer, self.EVIDENCE)

    def test_transposed_counts_are_caught(self):
        self.assertIsNotNone(
            self._check("5 of the 9 sensors are currently online, while 4 are offline."))
        self.assertIsNotNone(self._check("Online: 5, Offline: 4"))

    def test_wrong_fleet_wide_count_is_caught(self):
        self.assertIsNotNone(self._check("7 of the 9 sensors are online."))
        self.assertIsNotNone(self._check("3 of the 9 sensors are offline."))

    def test_correct_answers_are_not_rejected(self):
        for good in ("4 of the 9 sensors are online; 5 are offline.",
                     "4 of the 9 sensors are online, and 5 are offline.",
                     "- Online: 4\n- Offline: 5",
                     "Toilet1 is online. Z1 T1 is offline.",
                     "No sensors are currently online; all 9 are offline."):
            self.assertIsNone(self._check(good), good)

    def test_a_scoped_subset_is_not_a_contradiction(self):
        """One site's 2-of-3 is not the fleet's 4-of-9."""
        self.assertIsNone(self._check("At School Campus (3 sensors): 2 are online."))

    def test_disagreeing_tool_results_stand_the_check_down(self):
        """Two scopes in one evidence blob give no single value to check."""
        from grounding import _miscounted_connectivity

        two = (self.EVIDENCE + ' [other] {"online_count": 2, "offline_count": 1}')
        self.assertIsNone(_miscounted_connectivity("Online: 5, Offline: 4", two))

    def test_the_verdict_reaches_deterministic_check(self):
        from grounding import deterministic_check

        v = deterministic_check(
            "5 of the 9 sensors are currently online, while 4 are offline.",
            self.EVIDENCE, tool_calls=["latest_sensor_status"], is_data_question=True)
        self.assertFalse(v.grounded)
        self.assertIn("swapped", v.reason)


# --------------------------------------------------------------- BUG-36 ----
class Bug36AcknowledgementTreatedAsNoise(unittest.TestCase):
    """"fine" got "I didn't catch what you need. Could you please clarify?"

    The user was saying they were happy with the answer. It reached the agent,
    which judged a one-word message to be noise despite the prompt saying a
    short word never is. Acknowledgements are cheap to settle deterministically,
    so they no longer depend on the model's judgement - or cost a call.
    """

    def test_acknowledgements_are_settled_without_the_agent(self):
        from greeting import classify_smalltalk

        for word in ("fine", "good", "okay", "alright", "understood",
                     "theek hai", "accha", "badhiya"):
            self.assertEqual(classify_smalltalk(word), "thanks", word)

    def test_confirmations_still_reach_the_agent(self):
        """"yes" answers a question the assistant just asked - it needs history."""
        from greeting import classify_smalltalk

        for word in ("yes", "yeah", "yep", "sure"):
            self.assertIsNone(classify_smalltalk(word), word)

    def test_a_real_question_opening_with_one_is_not_swallowed(self):
        from greeting import classify_smalltalk

        self.assertIsNone(classify_smalltalk("fine but which one is offline"))


# --------------------------------------------------------------- BUG-37 ----
class Bug37SplitSessionsAcrossWorkers(unittest.TestCase):
    """Two workers over an in-process store lose the conversation at random.

    The Dockerfile ships WEB_CONCURRENCY=2 and its own comment says that is only
    safe with REDIS_URL set. With Redis refusing connections the store falls back
    to per-worker memory, so a follow-up answered by the other worker sees no
    history: "what about the other toilets?" came back as "please specify which
    location". Startup logged it, but /health still reported ok:true, so nothing
    a person actually looks at said the deployment was broken.
    """

    def test_two_workers_without_a_shared_store_is_reported(self):
        from api import degraded_conditions

        found = degraded_conditions(workers=2, sessions_shared=False)
        self.assertEqual(len(found), 1)
        self.assertIn("session_history_not_shared", found[0])
        self.assertIn("REDIS_URL", found[0])

    def test_healthy_combinations_report_nothing(self):
        from api import degraded_conditions

        self.assertEqual(degraded_conditions(workers=2, sessions_shared=True), [])
        self.assertEqual(degraded_conditions(workers=1, sessions_shared=False), [])

    @staticmethod
    def _reset_stateless(api, *, last_warn: float = 0.0) -> None:
        """Put the module counters back to a known state between tests."""
        api._STATELESS_COUNT = 0
        api._STATELESS_LAST_WARN = last_warn

    def test_a_request_without_a_session_id_is_not_silent(self):
        """No session_id means no memory at all - history() and append() no-op."""
        import api

        self._reset_stateless(api)
        with self.assertLogs("tms_agent.api", level="WARNING") as caught:
            self.assertTrue(api._note_stateless("", "rid-1", "/tmschat"))
        self.assertIn("conversation memory is DISABLED", "".join(caught.output))

    def test_the_stateless_warning_repeats_after_the_interval(self):
        """It used to warn once per PROCESS, so production never saw it again.

        124 of 218 logged requests arrived with no session id and not one of them
        produced a warning: the flag had been spent on the first, long before
        anyone looked. Rate limited, not one-shot.
        """
        import api

        self._reset_stateless(api)
        with self.assertLogs("tms_agent.api", level="WARNING"):
            api._note_stateless("", "rid-1", "/tmschat")

        # Immediately after, the warning is suppressed but still counted.
        with self.assertRaises(AssertionError):
            with self.assertLogs("tms_agent.api", level="WARNING"):
                api._note_stateless("", "rid-2", "/tmschat")

        # Once the interval has passed it warns again, quoting the running total.
        api._STATELESS_LAST_WARN = (
            time.monotonic() - api.STATELESS_WARN_INTERVAL_SEC - 1
        )
        with self.assertLogs("tms_agent.api", level="WARNING") as caught:
            api._note_stateless("", "rid-3", "/tmschat")
        self.assertIn("3 such requests", "".join(caught.output))

    def test_every_stateless_request_is_counted_for_health(self):
        """The count is what /health exposes; suppressed warnings still count."""
        import api

        self._reset_stateless(api, last_warn=time.monotonic())  # suppress logging
        for i in range(5):
            api._note_stateless("", f"rid-{i}", "/tmschat/stream")
        self.assertEqual(api.stateless_stats()["requests_without_session_id"], 5)

    def test_a_request_with_a_session_id_logs_nothing(self):
        import api

        self._reset_stateless(api)
        with self.assertRaises(AssertionError):
            with self.assertLogs("tms_agent.api", level="WARNING"):
                self.assertFalse(api._note_stateless("abc", "rid-3", "/tmschat"))
        self.assertEqual(api.stateless_stats()["requests_without_session_id"], 0)

    def test_strict_mode_refuses_a_request_with_no_session_id(self):
        """Opt-in: turn the silent degradation into an integration error."""
        import api

        app = api.create_app()
        with app.test_request_context():
            self.assertIsNone(api._session_required_response("", "rid-1"))  # off

            with patch.object(api, "REQUIRE_SESSION_ID", True):
                self.assertIsNone(api._session_required_response("abc", "rid-2"))
                refused = api._session_required_response("", "rid-3")
                self.assertIsNotNone(refused)
                body, status = refused
                self.assertEqual(status, 400)
                self.assertEqual(body.get_json()["error"], "session_id_required")


# --------------------------------------------------------------- BUG-38 ----
class Bug38WarningGasesMaskedByACritical(unittest.TestCase):
    """"Which toilets are in warning?" answered "none" while two had warnings.

    warning_count counts sensors whose WORST gas is warning. A sensor sitting at
    critical on one gas and warning on another therefore counted as critical
    only, and its warning gases vanished from every answer - the payload had no
    field that mentioned them, so the model could not have reported them even if
    it wanted to. Z2 T1 (H2S, CO2) and TOILET 1 (NH3) were invisible this way.
    """

    def _rows(self):
        # Warning bands are per-sensor (effective_<gas>_warning); spelled out here
        # so the test does not depend on tenant configuration. "Masked" is
        # critical on CO2 and warning on NH3 at the same time.
        return [
            {"device_id": "AA", "toilet_name": "Masked", "connectivity_status": "offline",
             "sensor_active": 1, "nh3": 30.0, "h2s": 0.0, "co2": 100000.0, "ch4": 0.0,
             "effective_nh3_warning": 25.0, "effective_co2_warning": 700.0},
            {"device_id": "BB", "toilet_name": "Clean", "connectivity_status": "online",
             "sensor_active": 1, "nh3": 0.0, "h2s": 0.0, "co2": 100.0, "ch4": 0.0,
             "effective_nh3_warning": 25.0, "effective_co2_warning": 700.0},
        ]

    def test_a_gas_in_warning_is_named_even_when_worst_is_critical(self):
        from tools.tool_output import summarize_sensor_status

        out = summarize_sensor_status(self._rows())
        masked = next(s for s in out["sensors"] if s["toilet_name"] == "Masked")
        self.assertEqual(masked["severity"]["worst"], "critical")
        self.assertEqual(masked["severity"]["nh3"], "warning")
        # worst-based counting still says zero...
        self.assertEqual(out["warning_count"], 0)
        # ...but the sensor is no longer invisible.
        self.assertIn("Masked", out["sensors_with_a_gas_in_warning"])
        self.assertEqual(out["gas_in_warning_count"], 1)

    def test_a_clean_sensor_is_not_listed(self):
        from tools.tool_output import summarize_sensor_status

        out = summarize_sensor_status(self._rows())
        self.assertNotIn("Clean", out["sensors_with_a_gas_in_warning"])

    def test_the_note_tells_the_model_not_to_answer_none(self):
        from tools.tool_output import summarize_sensor_status

        note = summarize_sensor_status(self._rows())["note"]
        self.assertIn("sensors_with_a_gas_in_warning", note)
        self.assertIn("never answer a bare", note)


# --------------------------------------------------------------- BUG-39 ----
class Bug39SizeTrimErasedThePayloadsOwnNote(unittest.TestCase):
    """Row-shedding overwrote `note`, deleting what the tool had said.

    Introduced with the row-aware truncation fix. A SQL result's note already
    records how many rows the DATABASE held ("Showing first 100 of 500"); after
    the overwrite the model saw only "80 of 100 omitted" and could report 100 as
    the total. On a large fleet it deleted the note explaining provisioned vs
    online and "use the computed severity" - exactly when the payload is big
    enough to need it.
    """

    def test_an_existing_note_survives_and_is_extended(self):
        import json
        from tools.tool_output import cap_json

        payload = {
            "sql": "SELECT ...", "row_count": 500, "truncated": True,
            "rows": [{"id": i, "blob": "x" * 100} for i in range(100)],
            "note": "Showing first 100 of 500 rows.",
        }
        out = json.loads(cap_json(payload, max_chars=3000))
        self.assertIn("Showing first 100 of 500 rows.", out["note"])
        self.assertIn("IN THIS RESULT", out["note"])
        self.assertEqual(out["row_count"], 500)      # the real total is intact
        self.assertLess(out["rows_shown"], out["rows_total"])

    def test_a_payload_without_a_note_still_gets_one(self):
        import json
        from tools.tool_output import cap_json

        out = json.loads(cap_json(
            {"rows": [{"id": i, "blob": "y" * 100} for i in range(40)]}, max_chars=2000))
        self.assertIn("dropped to stay within the token limit", out["note"])


# --------------------------------------------------------------- BUG-40 ----
class Bug40TodayCameFromTheAppClock(unittest.TestCase):
    """A date defaulted from the app clock, then compared with DATE(created_at).

    Relative windows use SQL NOW() and were always safe. Defaulted dates were
    not: the container ships without TZ, so it runs UTC while the data is
    written in IST, and "today's report" meant yesterday for the first 5.5 hours
    of every day - silently, with a plausible-looking empty result.
    """

    def setUp(self):
        import db

        db._TODAY_CACHE = (0.0, "")

    def tearDown(self):
        import db

        db._TODAY_CACHE = (0.0, "")

    def test_the_database_date_is_used_not_the_local_one(self):
        import db

        with patch.object(db, "run_query", return_value=[{"d": "2019-01-01"}]):
            self.assertEqual(db.db_today(), "2019-01-01")

    def test_the_answer_is_cached_rather_than_queried_per_call(self):
        import db

        with patch.object(db, "run_query", return_value=[{"d": "2019-01-01"}]) as q:
            db.db_today()
            db.db_today()
            db.db_today()
        self.assertEqual(q.call_count, 1)

    def test_a_database_outage_falls_back_instead_of_raising(self):
        import db
        from datetime import date

        with patch.object(db, "run_query", side_effect=RuntimeError("db down")):
            self.assertEqual(db.db_today(), str(date.today()))


# --------------------------------------------------------------- BUG-41 ----
class Bug41ImpossibleCleanerDurations(unittest.TestCase):
    """"Total Minutes: -27" was reported to the user as a fact.

    cleaner_log rows whose out_time precedes in_time carry a negative
    total_minutes. They were summed as if real, so a roster total could be
    negative - or quietly understated by a positive-looking number.
    """

    def _tool(self, rows):
        from unittest import mock
        import tools.agent_tools as at

        with mock.patch.object(at, "get_cleaner_roster", return_value=rows):
            tools = {t.name: t for t in at.build_tools(1, "super_admin")}
            return tools["list_cleaners"].invoke({})

    def test_suspect_rows_are_counted_and_explained(self):
        import json

        out = json.loads(self._tool([
            {"name": "A", "rfid": 1, "total_check_ins": 5,
             "total_minutes": 278, "suspect_duration_rows": 1},
        ]))
        self.assertEqual(out["suspect_duration_rows"], 1)
        self.assertIn("negative duration", out["note"])
        self.assertIn("EXCLUDED", out["note"])

    def test_clean_data_gets_no_warning_note(self):
        import json

        out = json.loads(self._tool([
            {"name": "A", "rfid": 1, "total_check_ins": 5,
             "total_minutes": 120, "suspect_duration_rows": 0},
        ]))
        self.assertNotIn("suspect_duration_rows", out)
        self.assertNotIn("note", out)
        self.assertEqual(out["cleaner_count"], 1)


if __name__ == "__main__":
    unittest.main()
