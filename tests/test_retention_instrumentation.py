import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")
FRONTEND = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


class RetentionInstrumentationTests(unittest.TestCase):
    def test_reminders_require_explicit_consent(self):
        self.assertIn("reminders_consent INT NOT NULL DEFAULT 0", MAIN)
        self.assertIn("reminders_enabled = int(u.get(\"reminders_consent\") or 0) == 1", MAIN)
        self.assertIn("reminders_consent=1 WHERE id=?", MAIN)
        self.assertIn("ALTER COLUMN remind_on SET DEFAULT 0", MAIN)

    def test_app_open_is_recorded_before_state_load(self):
        load = FRONTEND.split("async function load()", 1)[1].split("\n    }", 1)[0]
        self.assertLess(load.index("trackAppOpenIfNeeded();"), load.index("S = await api("))
        self.assertIn('trackConversion("app_load_success"', load)
        self.assertIn('trackConversion("app_load_error"', load)

    def test_signed_start_param_is_used_for_attribution(self):
        self.assertIn('user_data["_start_param"] = str(data.get("start_param") or "")[:64]', MAIN)
        self.assertIn("_record_startapp_attribution", MAIN)
        self.assertIn("ON CONFLICT(uid) DO UPDATE SET ", MAIN)

    def test_trial_can_start_after_first_saved_meal(self):
        self.assertIn("if saved_meals < 1:", MAIN)
        self.assertIn("Сначала сохраните первый приём пищи", MAIN)


if __name__ == "__main__":
    unittest.main()
