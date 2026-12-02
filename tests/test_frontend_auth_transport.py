import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class FrontendAuthTransportTests(unittest.TestCase):
    def test_mini_app_sends_init_data_only_in_header(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('url.searchParams.set("init_data"', source)
        self.assertIn('headers["X-Init-Data"] = initData', source)
        self.assertIn('sessionStorage.setItem("snapeat_init_data", initData)', source)

    def test_admin_sends_init_data_only_in_header(self):
        source = (ROOT / "static" / "admin.html").read_text(encoding="utf-8")
        self.assertNotIn('url.searchParams.set("init_data"', source)
        self.assertIn('headers["X-Init-Data"] = initData', source)
        self.assertIn('sessionStorage.setItem("snapeat_init_data", initData)', source)


if __name__ == "__main__":
    unittest.main()
