import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "processor"))

from scoring import level_for, score_request  # noqa: E402


class ScoringTests(unittest.TestCase):
    def test_medical_with_bleeding_is_critical(self):
        r = score_request("medical", 1, False, "Father is bleeding badly")
        self.assertEqual(r["score"], 85)
        self.assertEqual(r["level"], "CRITICAL")

    def test_trapped_rescue_is_critical(self):
        r = score_request("rescue", 1, False, "We are trapped on the roof")
        self.assertEqual(r["level"], "CRITICAL")

    def test_food_request_is_low(self):
        r = score_request("food", 1, False, "")
        self.assertEqual(r["score"], 35)
        self.assertEqual(r["level"], "LOW")

    def test_medical_always_outranks_food(self):
        medical = score_request("medical", 1)["score"]
        food = score_request("food", 10, True, "hungry")["score"]
        self.assertGreater(medical, food)

    def test_vulnerable_people_add_priority(self):
        plain = score_request("shelter", 1, False)["score"]
        vulnerable = score_request("shelter", 1, True)["score"]
        self.assertEqual(vulnerable - plain, 10)

    def test_people_bonus_is_capped(self):
        r = score_request("water", 500, False)
        self.assertEqual(r["score"], 45 + 10)

    def test_keyword_bonus_is_capped(self):
        r = score_request("other", 1, False, "trapped unconscious bleeding fire")
        self.assertEqual(r["score"], 15 + 30)

    def test_score_never_exceeds_100(self):
        r = score_request("medical", 1000, True, "unconscious bleeding trapped")
        self.assertEqual(r["score"], 100)

    def test_keywords_match_whole_words_only(self):
        # "fire" must not match inside "fireworks"
        r = score_request("other", 1, False, "fireworks celebration")
        self.assertEqual(r["score"], 15)

    def test_unknown_need_type_falls_back_to_other(self):
        self.assertEqual(score_request("banana")["score"], 15)

    def test_every_score_has_reasons(self):
        r = score_request("medical", 3, True, "injured")
        self.assertTrue(len(r["reasons"]) >= 3)

    def test_level_boundaries(self):
        self.assertEqual(level_for(85), "CRITICAL")
        self.assertEqual(level_for(84), "HIGH")
        self.assertEqual(level_for(65), "HIGH")
        self.assertEqual(level_for(64), "MEDIUM")
        self.assertEqual(level_for(40), "MEDIUM")
        self.assertEqual(level_for(39), "LOW")


if __name__ == "__main__":
    unittest.main()
