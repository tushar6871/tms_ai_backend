"""The system prompt actually contains the rules it was written to carry.

The bug these pin: `audience` was computed in three branches and then never
interpolated into the returned f-string, so every naming and grouping rule it
held was dead. Nothing caught it because nothing asserted on the prompt text.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests import conftest  # noqa: F401

from scope import UserScope


def _scope(**over):
    """A UserScope built by field name, so a field reorder cannot silently pass."""
    fields = {
        "user_id": 7,
        "role": "company_admin",
        "unrestricted": False,
        "company_ids": frozenset({4}),
        "location_ids": frozenset({10}),
        "area_ids": frozenset({20}),
        "toilet_ids": frozenset({30}),
        "sensor_ids": frozenset({40}),
        "windows": (),
        "source": "user_scope_assignment",
        "grants": {"company": set(), "location": {10}, "area": set(), "toilet": set()},
    }
    fields.update(over)
    return UserScope(**{k: v for k, v in fields.items()
                        if k in UserScope.__dataclass_fields__})


def _prompt(scope):
    """Build the prompt with the two DB-touching helpers stubbed out."""
    import agents.agent as agent_mod

    with mock.patch.object(agent_mod, "describe_schema_compact", return_value="(schema)"), \
         mock.patch.object(agent_mod, "shared_device_ids", return_value=[]), \
         mock.patch.object(agent_mod, "all_shared_device_ids", return_value=[]):
        return agent_mod._build_system_prompt(scope)


class AudienceIsActuallyInThePrompt(unittest.TestCase):
    """The regression test the dead-variable bug needed and never had."""

    def test_single_site_audience_present(self):
        text = _prompt(_scope())
        self.assertIn("AUDIENCE:", text)
        self.assertIn("single site", text)

    def test_multi_site_audience_groups_by_site(self):
        text = _prompt(_scope(location_ids=frozenset({10, 11})))
        self.assertIn("AUDIENCE:", text)
        self.assertIn("BY SITE", text)

    def test_unrestricted_audience(self):
        text = _prompt(_scope(unrestricted=True))
        self.assertIn("AUDIENCE:", text)
        self.assertIn("platform administrator", text)

    def test_empty_scope_gets_its_own_branch(self):
        # The old `else:` caught this case and told a user with no grants that
        # they were "responsible for a single site" - a site that does not exist.
        text = _prompt(_scope(location_ids=frozenset()))
        self.assertIn("AUDIENCE:", text)
        self.assertIn("no sites resolved", text)
        self.assertNotIn("single site", text)

    def test_no_unrendered_placeholders(self):
        for scope in (_scope(), _scope(unrestricted=True),
                      _scope(location_ids=frozenset())):
            text = _prompt(scope)
            for token in ("{audience}", "{access}", "{schema}", "{ambiguity}"):
                self.assertNotIn(token, text, token)


class RulesThePromptMustCarry(unittest.TestCase):
    def setUp(self):
        self.text = _prompt(_scope())

    def test_conversation_context_section(self):
        self.assertIn("CONVERSATION CONTEXT", self.text)
        # Pronoun resolution and the ban on redundant clarifying questions.
        self.assertIn("among this", self.text)
        self.assertIn("NEVER ask a clarifying question", self.text)

    def test_typo_tolerance_names_the_real_misspelling(self):
        self.assertIn("worning", self.text)

    def test_noise_rule_is_scoped_not_absolute(self):
        # It must no longer fire on a short word or a misspelt domain word.
        self.assertIn("NEVER noise", self.text)

    def test_resolve_name_is_not_terminal(self):
        self.assertIn("LOOKUP STEP", self.text)
        self.assertIn("FAILED TURN", self.text)

    def test_historical_ranges_route_away_from_sensor_master(self):
        self.assertIn("HISTORICAL RANGES", self.text)
        self.assertIn("alert_history", self.text)
        self.assertIn("NEVER sensor_master", self.text)

    def test_scope_labelling_rule(self):
        self.assertIn("STATE THE SCOPE OF EVERY COUNT", self.text)

    def test_table_rule_has_a_concrete_trigger(self):
        self.assertIn("3 or more items", self.text)

    def test_device_id_is_not_the_headline(self):
        self.assertIn("ONLY when the user supplied", self.text)

    def test_severity_section(self):
        self.assertIn("WARNING VS CRITICAL", self.text)
        self.assertIn("warning_bands_configured", self.text)
        self.assertIn("current_alerts", self.text)

    def test_both_counts_rule_is_conditional(self):
        # It used to be unconditional, which is why every answer carried
        # company-wide provisioned/online totals.
        self.assertIn("ASKS ABOUT active/working/online", self.text)


if __name__ == "__main__":
    unittest.main()
