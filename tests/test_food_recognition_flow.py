from pathlib import Path
import unittest


class FoodRecognitionFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")

    def test_analysis_shows_confidence_and_approximation_notice(self):
        self.assertIn("Уверенность AI:", self.source)
        self.assertIn("Оценка примерная", self.source)
        self.assertIn("субъективная оценка модели", self.source)

    def test_recognized_meal_can_be_saved_as_a_favorite_combo(self):
        self.assertIn("saveAiPreviewAsCombo", self.source)
        self.assertIn('api("/api/combos"', self.source)
        self.assertIn("★ Сохранить выбранное блюдо в избранное", self.source)

    def test_saved_meal_can_be_added_to_diary_or_deleted(self):
        self.assertIn("applySavedCombo", self.source)
        self.assertIn("deleteSavedCombo", self.source)
        self.assertIn("/apply", self.source)


if __name__ == "__main__":
    unittest.main()
