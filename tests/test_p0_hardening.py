from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class P0HardeningContractTests(unittest.TestCase):
    def test_privacy_notice_discloses_external_ai_processing(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("внешним AI-провайдерам", source)
        self.assertNotIn("фотографии и записи еды никуда не передаются", source)

    def test_chat_meal_is_consumed_and_saved_in_one_transaction(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def add_pending_chat_food_to_entries(")
        end = source.index("async def pop_pending_chat_food_db(", start)
        helper = source[start:end]
        self.assertIn("DELETE FROM pending_chat_food", helper)
        self.assertIn("RETURNING uid,day,meal,src,items_json,expires_at", helper)
        self.assertIn("INSERT INTO entries", helper)
        self.assertIn("return _run_in_conn(_op)", helper)

    def test_relay_signed_requests_are_the_default(self):
        relay_source = (ROOT.parent / "ai_relay_proxy_render" / "app.py")
        if not relay_source.exists():
            self.skipTest("Relay repository is checked out separately")
        self.assertIn('_clean_env("RELAY_REQUIRE_SIGNATURE", "1")', relay_source.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
