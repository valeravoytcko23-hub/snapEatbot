import unittest
from decimal import Decimal
from datetime import datetime, timezone
from ai_cost_policy import estimate_cost_usd, mealplan_uses_ai, operation_credits, rolling_period

class MealPlanCostPolicyTests(unittest.TestCase):
    def test_free_trial_uses_local_generation(self): self.assertFalse(mealplan_uses_ai("free_trial"))
    def test_pro_and_paid_ticket_can_use_ai(self):
        self.assertTrue(mealplan_uses_ai("pro")); self.assertTrue(mealplan_uses_ai("ticket"))
    def test_unknown_or_empty_source_fails_closed(self):
        self.assertFalse(mealplan_uses_ai("")); self.assertFalse(mealplan_uses_ai(None)); self.assertFalse(mealplan_uses_ai("unknown"))

class WeightedCreditPolicyTests(unittest.TestCase):
    def test_operation_costs(self):
        self.assertEqual(operation_credits("food_text"), 1)
        self.assertEqual(operation_credits("food_photo"), 2)
        self.assertEqual(operation_credits("weekly_mealplan"), 15)
    def test_unknown_operation_fails_closed(self):
        with self.assertRaises(ValueError): operation_credits("unknown")
    def test_pro_period_uses_rolling_30_days(self):
        start=1_700_000_000
        self.assertEqual(rolling_period(start+86400,start)[0], start)
        self.assertEqual(rolling_period(start+31*86400,start)[0], start+30*86400)
    def test_free_period_uses_calendar_month(self):
        ts=int(datetime(2026,12,14,tzinfo=timezone.utc).timestamp())
        start,end,key=rolling_period(ts)
        self.assertEqual(key,"2026-12")
        self.assertEqual(datetime.fromtimestamp(start,timezone.utc).strftime("%Y-%m-%d"),"2026-12-01")
        self.assertEqual(datetime.fromtimestamp(end,timezone.utc).strftime("%Y-%m-%d"),"2027-01-01")
    def test_missing_model_prices_fail_closed(self):
        with self.assertRaises(ValueError): estimate_cost_usd(100,100,0,0)
    def test_cost_estimate(self):
        self.assertEqual(estimate_cost_usd(1_000_000,500_000,"0.15","0.60"),Decimal("0.450000"))

if __name__ == "__main__": unittest.main()
