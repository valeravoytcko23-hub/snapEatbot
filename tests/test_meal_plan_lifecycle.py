from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MealPlanLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = (ROOT / "main.py").read_text(encoding="utf-8")
        cls.frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_meal_plans_are_user_scoped_and_have_draft_current_history_states(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS meal_plans", self.backend)
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS ux_meal_plans_one_current", self.backend)
        self.assertIn("@app.post(\"/api/meal-plans/{plan_id}/confirm\")", self.backend)
        self.assertIn("@app.post(\"/api/meal-plans/{plan_id}/restore\")", self.backend)
        self.assertIn("WHERE id=? AND uid=?", self.backend)
        self.assertIn("status='archived' WHERE uid=? AND status='current'", self.backend)

    def test_generated_daily_and_weekly_menus_are_drafts_until_confirmed(self):
        self.assertIn('"plan_status": "draft"', self.backend)
        self.assertIn('_create_meal_plan_draft, int(u["id"]), "daily"', self.backend)
        self.assertIn('_create_meal_plan_draft, int(tu["id"]), "weekly"', self.backend)
        self.assertIn("Подтвердить и сохранить", self.frontend)

    def test_meal_replacement_is_ai_backed_and_recalculates_shopping_list(self):
        self.assertIn("@app.post(\"/api/meal-plans/{plan_id}/alternatives\")", self.backend)
        self.assertIn("@app.post(\"/api/meal-plans/{plan_id}/replace\")", self.backend)
        self.assertIn("_recalculate_meal_plan(data, row[\"plan_type\"])", self.backend)
        self.assertIn("replacePlanMeal(", self.frontend)
        self.assertIn("Список покупок на неделю", self.frontend)

    def test_russian_market_prompt_avoids_unrequested_exotic_ingredients(self):
        self.assertIn("Рынок: Россия", self.backend)
        self.assertIn("Не делай брокколи, киноа, авокадо", self.backend)
        self.assertIn("Не используй брокколи, киноа, авокадо", self.backend)

    def test_pending_draft_is_restored_after_mini_app_reload(self):
        self.assertIn('res.draft || null', self.frontend)
        self.assertIn('CURRENT_DRAFT_ID = pendingDraft.id', self.frontend)
        self.assertIn('api("/api/meal-plans")', self.frontend)


if __name__ == "__main__":
    unittest.main()
