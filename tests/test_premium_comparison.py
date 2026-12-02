from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PremiumComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        cls.backend = (ROOT / "main.py").read_text(encoding="utf-8")

    def test_paywall_lists_real_premium_features(self):
        paywall = self.frontend.split("function openTariffsSheet()", 1)[1].split(
            "function renderGamificationPage", 1
        )[0]
        for feature in (
            "AI-анализ еды",
            "Персональные рационы",
            "Недельное меню",
            "Расширенная аналитика",
            "Персональные AI-инсайты",
            "Быстрый повтор еды",
        ):
            with self.subTest(feature=feature):
                self.assertIn(feature, paywall)

    def test_free_features_are_explicitly_shown_as_included(self):
        paywall = self.frontend.split("function openTariffsSheet()", 1)[1].split(
            "function renderGamificationPage", 1
        )[0]
        for feature in ("Дневник питания", "ручное добавление еды", "базовая статистика", "напоминания"):
            with self.subTest(feature=feature):
                self.assertIn(feature, paywall)

    def test_payment_actions_use_existing_billing_flows(self):
        paywall = self.frontend.split("function openTariffsSheet()", 1)[1].split(
            "function renderGamificationPage", 1
        )[0]
        self.assertIn("buyStars(", paywall)
        self.assertIn("buyYooKassa(", paywall)
        self.assertIn('item.id === "sub_30d"', paywall)

    def test_pro_limits_are_read_from_backend_state(self):
        self.assertIn('"effective_pro_daily_limit": pro_daily_limit', self.backend)
        self.assertIn('"effective_pro_monthly_cap": global_pro_month_cap', self.backend)
        self.assertIn('global_pro_limit = _get_admin_int_setting("pro_daily_limit", PRO_LIMIT)', self.backend)
        self.assertIn('global_pro_month_cap = _get_admin_int_setting("pro_monthly_cap", PRO_MONTHLY_REQUEST_CAP)', self.backend)

    def test_admin_setting_defaults_do_not_call_later_defined_helpers(self):
        defaults = self.backend.split("_ADMIN_SETTING_DEFAULTS = {", 1)[1].split("\n}", 1)[0]
        self.assertIn('"free_monthly_limit": FREE_MONTHLY_LIMIT', defaults)
        self.assertIn('"pro_daily_limit": PRO_LIMIT', defaults)
        self.assertIn('"pro_monthly_cap": PRO_MONTHLY_REQUEST_CAP', defaults)
        self.assertNotIn("_get_admin_int_setting(", defaults)

    def test_blocked_user_keeps_forbidden_status(self):
        auth = self.backend.split("def auth(init: str)", 1)[1].split("\ndef require_admin", 1)[0]
        self.assertIn("except HTTPException:\n        raise", auth)


if __name__ == "__main__":
    unittest.main()
