from pathlib import Path
import ast
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MealPlanLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = (ROOT / "main.py").read_text(encoding="utf-8")
        cls.frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_fastapi_route_method_and_path_pairs_are_unique(self):
        tree = ast.parse(self.backend)
        routes = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                    continue
                if not isinstance(decorator.func.value, ast.Name) or decorator.func.value.id != "app":
                    continue
                if decorator.func.attr not in {"get", "post", "put", "patch", "delete"}:
                    continue
                if decorator.args and isinstance(decorator.args[0], ast.Constant):
                    routes.append((decorator.func.attr.upper(), decorator.args[0].value))
        self.assertEqual(len(routes), len(set(routes)), "Duplicate FastAPI method/path route detected")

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

    def test_local_daily_fallback_uses_common_foods_and_respects_exclusions(self):
        start = self.backend.index("def _local_mealplan_fallback(")
        end = self.backend.index("async def ask_mealplan_ai(", start)
        fallback = self.backend[start:end]
        self.assertNotIn("Брокколи", fallback)
        self.assertNotIn("Киноа", fallback)
        self.assertIn("_meal_plan_exclusion_terms(excluded)", fallback)

    def test_replacement_payload_is_validated_and_allergy_checked(self):
        self.assertIn("option_index: int = Field(ge=0, le=2)", self.backend)
        self.assertIn("В выбранной замене есть продукт из списка исключений", self.backend)
        self.assertIn("def _replace_meal_plan_draft", self.backend)

    def test_pantry_is_user_scoped_and_influences_generation_and_shopping(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS user_pantry", self.backend)
        self.assertIn('@app.get("/api/pantry")', self.backend)
        self.assertIn('@app.post("/api/pantry")', self.backend)
        self.assertIn('@app.delete("/api/pantry/{item_id}")', self.backend)
        self.assertIn("WHERE uid=?", self.backend)
        self.assertIn("_mealplan_preferences_with_pantry", self.backend)
        self.assertIn("renderShoppingList(WEEK_MENU_DATA.grocery || [])", self.frontend)
        self.assertIn("Что есть дома", self.frontend)

    def test_ingredient_replacement_uses_server_stored_ai_options(self):
        self.assertIn('@app.post("/api/meal-plans/{plan_id}/ingredient-alternatives")', self.backend)
        self.assertIn('@app.post("/api/meal-plans/{plan_id}/ingredient-replace")', self.backend)
        self.assertIn("def _store_meal_plan_options", self.backend)
        self.assertIn("def _apply_meal_plan_ingredient_option", self.backend)
        self.assertIn("option_index: int = Field(ge=0, le=2)", self.backend)
        self.assertIn("replacePlanIngredient(", self.frontend)

    def test_full_meal_replacement_does_not_trust_browser_nutrition_payload(self):
        self.assertIn("option_index: int = Field(ge=0, le=2)", self.backend)
        self.assertIn("kind='meal'", self.backend)
        self.assertIn("option_index: optionIndex", self.frontend)
        self.assertNotIn("meal_index: mealIndex, meal", self.frontend)

    def test_weekly_meals_can_be_repeated_without_replacing_other_slots(self):
        self.assertIn('@app.post("/api/meal-plans/{plan_id}/repeat")', self.backend)
        self.assertIn("def _repeat_meal_plan_draft", self.backend)
        self.assertIn('if m.get("meal") == source.get("meal")', self.backend)
        self.assertIn("repeatPlanMeal(", self.frontend)
        self.assertIn("applyRepeatPlanMeal(", self.frontend)

    def test_meal_or_ingredient_changes_invalidate_batch_prep(self):
        self.assertGreaterEqual(self.backend.count('data.pop("prep", None)'), 3)
        self.assertIn("PREP_PLAN_DATA = null;", self.frontend)

    def test_batch_cooking_is_ai_backed_and_persisted(self):
        self.assertIn('@app.post("/api/meal-plans/{plan_id}/prep")', self.backend)
        self.assertIn("def _save_meal_plan_prep", self.backend)
        self.assertIn("await _call_gemini_raw", self.backend)
        self.assertIn("generateBatchPrep()", self.frontend)
        self.assertIn("renderBatchPrep()", self.frontend)

    def test_weekly_cached_generation_still_consumes_quota(self):
        weekly = self.backend[self.backend.index("async def ai_weekly_plan("):]
        cached_start = weekly.index("if cached is not None:")
        consume_index = weekly.index("consume_mealplan_quota", cached_start)
        refund_index = weekly.index("refund_mealplan_quota", cached_start)
        return_index = weekly.index("return cached_result", cached_start)
        self.assertLess(cached_start, consume_index)
        self.assertLess(consume_index, return_index)
        self.assertLess(refund_index, return_index)

    def test_meal_plan_targets_are_explicit_and_review_threshold_is_not_too_loose(self):
        self.assertIn("эти значения — персональная дневная норма конкретного пользователя", self.backend)
        self.assertIn("отклонению не более 10%", self.backend)
        self.assertIn("needs_review = any(abs(value) > 15", self.backend)
        self.assertIn('"target": dict(targets)', self.backend)
        self.assertIn('"week_deviation_pct": week_deviations', self.backend)

    def test_deterministic_balancer_is_bounded_and_moves_toward_target(self):
        tree = ast.parse(self.backend)
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_balance_meal_plan")
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<balancer>", "exec"), namespace)
        meals = [{"items": [
            {"name": "rice", "grams": 100.0, "kcal": 130.0, "p": 2.7, "f": 0.3, "c": 28.0},
            {"name": "chicken", "grams": 100.0, "kcal": 165.0, "p": 31.0, "f": 3.6, "c": 0.0},
        ]}]
        target = {"kcal": 400, "p": 50, "f": 6, "c": 42}
        def error():
            totals = {key: sum(item[key] for meal in meals for item in meal["items"]) for key in target}
            return sum(((totals[key] - target[key]) / target[key]) ** 2 for key in target)
        before = error()
        changed = namespace["_balance_meal_plan"](meals, target)
        self.assertTrue(changed)
        self.assertLess(error(), before)
        for item in meals[0]["items"]:
            self.assertGreaterEqual(item["grams"], 65.0)
            self.assertLessEqual(item["grams"], 150.0)
    def test_weekly_local_fallback_returns_the_same_personal_target_contract(self):
        self.assertIn('"week_target": week_target', self.backend)
        self.assertIn('"week_totals": week_totals', self.backend)
        self.assertIn('_balance_meal_plan(meals, targets)', self.backend)
        self.assertIn('grocery = {}', self.backend[self.backend.index('def _local_weekly_mealplan_fallback'):self.backend.index('async def ask_ai_weekly_plan')])

    def test_pending_draft_is_restored_after_mini_app_reload(self):
        self.assertIn('res.draft || null', self.frontend)
        self.assertIn('CURRENT_DRAFT_ID = pendingDraft.id', self.frontend)
        self.assertIn('api("/api/meal-plans")', self.frontend)


if __name__ == "__main__":
    unittest.main()
