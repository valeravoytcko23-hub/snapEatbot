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



    def test_barcode_product_can_be_saved_to_diary(self):
        backend = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        add_req_start = backend.index("class AddReq(BaseModel):")
        add_req_end = backend.index("\n\n", add_req_start)
        add_req_schema = backend[add_req_start:add_req_end]

        self.assertIn('AI_PREVIEW_SRC = "barcode"', self.source)
        self.assertIn('src: AI_PREVIEW_SRC || "text"', self.source)
        self.assertIn('"barcode"', add_req_schema)

    def test_retention_query_uses_bigint_for_millisecond_bounds(self):
        backend = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        retention_start = backend.index('@app.get("/api/admin/retention")')
        retention_end = backend.index('\n\n@app.', retention_start + 1)
        retention_handler = backend[retention_start:retention_end]
        self.assertIn("WHERE ts >= ?::bigint * 1000 AND ts < ?::bigint * 1000", retention_handler)



    def test_barcode_not_found_is_not_misreported_as_provider_outage(self):
        backend = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        start = backend.index('@app.get("/api/barcode/{code}")')
        end = backend.index('@app.get("/api/suggest")', start)
        handler = backend[start:end]
        self.assertIn("if response.status_code == 404:", handler)
        self.assertIn("/api/v0/product/{lookup_code}.json", handler)
        self.assertIn("_barcode_lookup_candidates(code, barcode_format)", handler)
        self.assertIn("for lookup_code in lookup_codes", handler)
        self.assertIn('raise HTTPException(404, "Продукт не найден в базе штрихкодов.', handler)
        self.assertIn("except HTTPException:", handler)

    def test_ai_provider_fallback_has_bounded_timeouts(self):
        backend = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertIn("16.0 if has_image else 12.0", backend)
        self.assertIn("18.0 if has_image else 12.0", backend)
        self.assertIn("45.0 if has_image else 30.0", backend)
        self.assertIn('_set_provider_cooldown("AI Relay:primary", 180)', backend)

if __name__ == "__main__":
    unittest.main()
