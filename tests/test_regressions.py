"""One test per audited bug. Named by bug id so a failure points at the finding."""
from __future__ import annotations

import time
import unittest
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
        from config import get_settings
        s = get_settings()
        self.assertLessEqual(s.tms_openai_timeout_sec, 600)
        self.assertGreater(s.tms_openai_max_retries, 2)  # more than the SDK default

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


if __name__ == "__main__":
    unittest.main()
