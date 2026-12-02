import unittest

from ai_cost_policy import mealplan_uses_ai


class MealPlanCostPolicyTests(unittest.TestCase):
    def test_free_trial_uses_local_generation(self):
        self.assertFalse(mealplan_uses_ai("free_trial"))

    def test_pro_and_paid_ticket_can_use_ai(self):
        self.assertTrue(mealplan_uses_ai("pro"))
        self.assertTrue(mealplan_uses_ai("ticket"))

    def test_unknown_or_empty_source_fails_closed(self):
        self.assertFalse(mealplan_uses_ai(""))
        self.assertFalse(mealplan_uses_ai(None))
        self.assertFalse(mealplan_uses_ai("unknown"))


if __name__ == "__main__":
    unittest.main()
