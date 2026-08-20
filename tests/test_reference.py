"""Reference data must be grounded, and limit types must never be conflated.

Live failure this guards against: asked to compare readings to WHO standards, the
assistant answered from memory, quoted WHO's H2S *odour annoyance* threshold
(0.005 ppm) as if it were a health limit, and advised tightening the configured
5 ppm alarm - roughly a 1000x change for no safety benefit.
"""
from __future__ import annotations

import unittest

from tests import conftest  # noqa: F401

import reference


class TestLookup(unittest.TestCase):
    def test_aliases_resolve(self):
        for term in ("h2s", "H2S", "hydrogen sulfide", "hydrogen sulphide", "rotten egg"):
            self.assertEqual(reference.lookup(term)["gas"], "h2s", term)
        self.assertEqual(reference.lookup("ammonia")["gas"], "nh3")
        self.assertEqual(reference.lookup("carbon dioxide")["gas"], "co2")

    def test_blank_returns_everything(self):
        self.assertEqual(set(reference.lookup("")["gases"]), {"nh3", "h2s", "co2", "ch4"})

    def test_unknown_gas_refuses_rather_than_inventing(self):
        out = reference.lookup("radon")
        self.assertIn("error", out)
        self.assertIn("available", out)
        self.assertIn("from memory", out["note"])

    def test_every_limit_declares_body_kind_and_averaging(self):
        for key, entry in reference.GASES.items():
            for lim in entry["limits"]:
                for field in ("value", "unit", "averaging", "body", "kind"):
                    self.assertIn(field, lim, f"{key} limit missing {field}")

    def test_disclaimer_present(self):
        self.assertIn("not a substitute", reference.lookup("h2s")["disclaimer"])


class TestLimitTypesAreDistinguished(unittest.TestCase):
    """The specific confusion that produced bad advice."""

    def test_h2s_odour_threshold_is_labelled_as_not_a_health_limit(self):
        limits = reference.GASES["h2s"]["limits"]
        odour = [l for l in limits if l["value"] == 0.005][0]
        self.assertIn("ODOUR", odour["kind"].upper())
        self.assertIn("NOT a health limit", odour["kind"])

    def test_h2s_has_a_separate_health_guideline(self):
        limits = reference.GASES["h2s"]["limits"]
        health = [l for l in limits if "health-based" in l["kind"]]
        self.assertTrue(health, "WHO health guideline must be present")
        self.assertGreater(health[0]["value"], 0.005,
                           "health guideline must be higher than the odour threshold")

    def test_who_position_warns_against_the_category_error(self):
        self.assertIn("category error", reference.GASES["h2s"]["who_position"])

    def test_co2_1000ppm_is_not_attributed_to_who(self):
        co2 = reference.GASES["co2"]
        thousand = [l for l in co2["limits"] if l["value"] == 1000][0]
        self.assertNotIn("WHO", thousand["body"])
        self.assertIn("NOT a health limit", thousand["kind"])
        self.assertIn("does not set", co2["who_position"])


class TestCompare(unittest.TestCase):
    def test_reading_is_placed_against_each_limit_kind(self):
        out = reference.compare("h2s", 2.5)
        kinds = [c["kind"] for c in out["comparisons"]]
        self.assertTrue(any("ODOUR" in k.upper() for k in kinds))
        self.assertTrue(any("occupational" in k for k in kinds))

    def test_configured_threshold_sits_at_the_stel(self):
        """5 ppm is the ACGIH STEL - the configured alarm is defensible.

        Match on the limit KIND, not on the string "5 ppm": that substring also
        appears inside "0.005 ppm" and silently selected the odour row.
        """
        out = reference.compare("h2s", 2.5)
        stel = [c for c in out["comparisons"]
                if c["kind"] == "short-term occupational limit"][0]
        self.assertTrue(stel["limit"].startswith("5 ppm"))
        self.assertFalse(stel["reading_exceeds"],
                         "2.5 ppm must sit below the 5 ppm STEL")

    def test_caution_text_explains_averaging(self):
        self.assertIn("8-hour", reference.compare("h2s", 2.5)["caution"])

    def test_unknown_gas_falls_through_to_refusal(self):
        self.assertIn("error", reference.compare("radon", 1.0))


class TestToolsExposed(unittest.TestCase):
    def test_reference_tools_are_registered(self):
        import tools.agent_tools as at
        at._TOOLS_CACHE.clear()
        try:
            names = {t.name for t in at.build_tools(7, "COMPANY_ADMIN")}
        except Exception as exc:
            self.skipTest(f"database unavailable: {exc}")
        self.assertIn("gas_reference", names)
        self.assertIn("compare_to_standards", names)


class TestLanguagePolicy(unittest.TestCase):
    def test_prompt_requires_english_replies(self):
        from agents.agent import _build_system_prompt
        from scope import UserScope
        try:
            prompt = _build_system_prompt(UserScope(user_id=1, role="super_admin",
                                                    unrestricted=True))
        except Exception as exc:
            self.skipTest(f"database unavailable: {exc}")
        self.assertIn("ALWAYS REPLY IN ENGLISH", prompt)
        self.assertIn("Hinglish", prompt)

    def test_prompt_forbids_standards_from_memory(self):
        from agents.agent import _build_system_prompt
        from scope import UserScope
        try:
            prompt = _build_system_prompt(UserScope(user_id=1, role="super_admin",
                                                    unrestricted=True))
        except Exception as exc:
            self.skipTest(f"database unavailable: {exc}")
        self.assertIn("Never quote WHO/OSHA/NIOSH/ACGIH figures from memory", prompt)


if __name__ == "__main__":
    unittest.main()
