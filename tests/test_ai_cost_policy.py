import unittest
from decimal import Decimal
from datetime import datetime, timezone
from ai_billing import FREE_MONTHLY_CREDITS, PRO_PERIOD_CREDITS, PRO_DAILY_CREDITS, estimate_cost_usd, food_feature, mealplan_uses_ai, operation_credits, rolling_period, weekly_period_key

class WeightedCreditPolicyTests(unittest.TestCase):
 def test_allowances(self):
  self.assertEqual(FREE_MONTHLY_CREDITS,5); self.assertEqual(PRO_PERIOD_CREDITS,100); self.assertEqual(PRO_DAILY_CREDITS,10)
 def test_costs(self):
  self.assertEqual(operation_credits("food_text"),1); self.assertEqual(operation_credits("food_voice"),2); self.assertEqual(operation_credits("food_photo"),2)
  self.assertEqual(operation_credits("weekly_mealplan"),10); self.assertEqual(operation_credits("daily_mealplan"),5)
 def test_unknown_operation_fails_closed(self):
  with self.assertRaises(ValueError): operation_credits("unknown")
 def test_periods(self):
  ts=int(datetime(2026,12,14,tzinfo=timezone.utc).timestamp()); start,end,key=rolling_period(ts)
  self.assertEqual(key,"2026-12"); self.assertEqual(datetime.fromtimestamp(start,timezone.utc).strftime("%Y-%m-%d"),"2026-12-01")
  anchor=1_700_000_000; self.assertEqual(rolling_period(anchor+31*86400,anchor)[0],anchor+30*86400)
 def test_model_prices_must_be_configured(self):
  with self.assertRaises(ValueError): estimate_cost_usd(100,100,0,0)
  self.assertEqual(estimate_cost_usd(1_000_000,500_000,"0.15","0.60"),Decimal("0.450000"))
 def test_food_feature_selection(self):
  self.assertEqual(food_feature("hi"),"food_text"); self.assertEqual(food_feature("hi",voice=True),"food_voice"); self.assertEqual(food_feature("","b64"),"food_photo")
  self.assertEqual(food_feature("","b64",True),"food_label")
 def test_weekly_mealplan_period_uses_moscow_iso_week(self):
  # 2026-12-14 00:30 Moscow is still 2026-12-13 UTC.
  ts=int(datetime(2026,12,13,21,30,tzinfo=timezone.utc).timestamp())
  self.assertEqual(weekly_period_key(ts),"2026-W51")
  next_week=int(datetime(2026,12,20,21,30,tzinfo=timezone.utc).timestamp())
  self.assertEqual(weekly_period_key(next_week),"2026-W52")
 def test_free_mealplan_is_local_only(self):
  self.assertFalse(mealplan_uses_ai("free_trial")); self.assertFalse(mealplan_uses_ai("unknown")); self.assertTrue(mealplan_uses_ai("pro"))

if __name__=="__main__": unittest.main()
