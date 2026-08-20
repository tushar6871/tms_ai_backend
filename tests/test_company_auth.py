from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from tests import conftest  # noqa: F401

from company_auth import (
    UNAUTHORIZED_MESSAGE,
    get_user_company_ids,
    validate_company_chat_access,
)


class CompanyAuthTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = patch.dict(
            os.environ,
            {"ENABLE_COMPANY_CHAT_AUTH": "true"},
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    @patch("db.run_query")
    def test_get_user_company_ids_merges_direct_and_assignments(self, mock_run_query):
        mock_run_query.side_effect = [
            [{"company_id": 10}],
            [{"company_id": 20}, {"company_id": 30}],
        ]
        self.assertEqual(get_user_company_ids(2), {10, 20, 30})

    @patch("db.run_query")
    def test_validate_denies_missing_company_id_when_enabled(self, mock_run_query):
        mock_run_query.return_value = [{"company_id": 10}]
        authorized, message = validate_company_chat_access(2, None)
        self.assertFalse(authorized)
        self.assertEqual(message, UNAUTHORIZED_MESSAGE)

    @patch("db.run_query")
    def test_validate_denies_mismatch(self, mock_run_query):
        mock_run_query.side_effect = [
            [{"role": "USER"}],       # role lookup (never trusts the caller)
            [{"company_id": 10}],
            [],
        ]
        authorized, message = validate_company_chat_access(2, 99)
        self.assertFalse(authorized)
        self.assertEqual(message, UNAUTHORIZED_MESSAGE)

    @patch("db.run_query")
    def test_validate_allows_matching_direct_company(self, mock_run_query):
        mock_run_query.side_effect = [
            [{"role": "USER"}],
            [{"company_id": 10}],
            [],
        ]
        authorized, message = validate_company_chat_access(2, 10)
        self.assertTrue(authorized)
        self.assertIsNone(message)

    @patch("db.run_query")
    def test_validate_allows_matching_assignment_company(self, mock_run_query):
        mock_run_query.side_effect = [
            [{"role": "USER"}],
            [{"company_id": None}],
            [{"company_id": 20}],
        ]
        authorized, message = validate_company_chat_access(2, 20)
        self.assertTrue(authorized)
        self.assertIsNone(message)

    @patch("db.run_query")
    def test_validate_allows_platform_admin_for_any_company(self, mock_run_query):
        """Platform admin is granted from the DATABASE role, not the caller's claim."""
        mock_run_query.side_effect = [[{"role": "SUPER_ADMIN"}]]
        authorized, message = validate_company_chat_access(2, 99, "super_admin")
        self.assertTrue(authorized)
        self.assertIsNone(message)
        mock_run_query.assert_called()  # the DB must be consulted

    @patch("db.run_query")
    def test_claimed_admin_role_is_ignored(self, mock_run_query):
        """Regression (BUG-09): X-User-Role: super_admin used to bypass the gate."""
        mock_run_query.side_effect = [
            [{"role": "CLEANER"}],    # the database disagrees with the claim
            [{"company_id": 4}],
            [],
        ]
        authorized, message = validate_company_chat_access(8, 5, "super_admin")
        self.assertFalse(authorized)
        self.assertEqual(message, UNAUTHORIZED_MESSAGE)

    @patch("db.run_query")
    def test_unknown_user_is_not_admin(self, mock_run_query):
        """Regression (BUG-01): a missing user row must never imply privilege."""
        mock_run_query.side_effect = [[], [], []]
        authorized, _ = validate_company_chat_access(999999, 1, "admin")
        self.assertFalse(authorized)

    @patch("db.run_query")
    def test_validate_admin_still_needs_a_company_id(self, mock_run_query):
        mock_run_query.side_effect = [[{"role": "SUPER_ADMIN"}]]
        authorized, message = validate_company_chat_access(2, None, "super_admin")
        self.assertFalse(authorized)
        self.assertEqual(message, UNAUTHORIZED_MESSAGE)

    @patch("db.run_query")
    def test_validate_non_admin_role_stays_restricted(self, mock_run_query):
        mock_run_query.side_effect = [
            [{"role": "CLEANER"}],
            [{"company_id": 10}],
            [],
        ]
        authorized, message = validate_company_chat_access(2, 99, "cleaner")
        self.assertFalse(authorized)
        self.assertEqual(message, UNAUTHORIZED_MESSAGE)

    @patch("company_auth.get_settings")
    def test_validate_skipped_when_disabled(self, mock_get_settings):
        mock_get_settings.return_value.enable_company_chat_auth = False
        authorized, message = validate_company_chat_access(2, None)
        self.assertTrue(authorized)
        self.assertIsNone(message)


class ApiCompanyAuthTests(unittest.TestCase):
    def setUp(self):
        from api import create_app

        self.app = create_app()
        self.client = self.app.test_client()

    @patch("api.validate_company_chat_access", return_value=(False, UNAUTHORIZED_MESSAGE))
    def test_chat_returns_403_before_processing(self, _mock_validate):
        resp = self.client.post(
            "/tmschat",
            json={"query": "status of toilets", "company_id": 99},
            headers={"X-User-Id": "2", "X-User-Role": "manager"},
        )
        self.assertEqual(resp.status_code, 403)
        body = resp.get_json()
        self.assertFalse(body["authorized"])
        self.assertEqual(body["answer"], UNAUTHORIZED_MESSAGE)
        self.assertEqual(body["error"], "company_auth_denied")

    @patch("api.validate_company_chat_access", return_value=(True, None))
    @patch("api.run_query", return_value={"final_answer": "ok"})
    def test_chat_proceeds_when_authorized(self, _mock_run_query, _mock_validate):
        resp = self.client.post(
            "/tmschat",
            json={"query": "status of toilets", "company_id": 10, "session_id": "abc-123"},
            headers={"X-User-Id": "2", "X-User-Role": "manager"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["answer"], "ok")

    @patch("api.validate_company_chat_access", return_value=(False, UNAUTHORIZED_MESSAGE))
    def test_authorize_endpoint_returns_403(self, _mock_validate):
        resp = self.client.post(
            "/tmschat/authorize",
            json={"company_id": 99},
            headers={"X-User-Id": "2"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["answer"], UNAUTHORIZED_MESSAGE)

    @patch("api.validate_company_chat_access", return_value=(True, None))
    def test_authorize_endpoint_returns_ok(self, _mock_validate):
        resp = self.client.post(
            "/tmschat/authorize",
            json={"company_id": 10},
            headers={"X-User-Id": "2"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["authorized"])


if __name__ == "__main__":
    unittest.main()
