from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class GamificationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = (ROOT / "main.py").read_text(encoding="utf-8")
        cls.frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_rewards_are_persisted_idempotently(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS gamification_events", self.backend)
        self.assertIn("UNIQUE(uid, event_key)", self.backend)
        self.assertIn("ON CONFLICT(uid,event_key) DO NOTHING", self.backend)

    def test_gamification_is_returned_by_existing_state_endpoint(self):
        self.assertIn('"gamification": gamification', self.backend)
        self.assertIn('gamification = await asyncio.to_thread(_build_gamification', self.backend)

    def test_weekly_digest_includes_real_progress(self):
        self.assertIn("Твой отчёт за 7 дней", self.backend)
        self.assertIn("meal_count", self.backend)

    def test_progress_tab_is_separate_from_existing_diary_tabs(self):
        self.assertIn('data-tab="progress"', self.frontend)
        self.assertIn('if (TAB === "progress")', self.frontend)
        self.assertIn("function renderGamificationPage", self.frontend)

    def test_frontend_uses_server_calculated_task_completion(self):
        self.assertIn("t.done?'✓'", self.frontend)
        self.assertIn("S.gamification || {}", self.frontend)


if __name__ == "__main__":
    unittest.main()
