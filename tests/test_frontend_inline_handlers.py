import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class FrontendInlineHandlerTests(unittest.TestCase):
    def assert_inline_handlers_use_js_arg(self, path):
        source = (ROOT / path).read_text(encoding="utf-8")
        self.assertIn("function jsArg(v)", source)
        self.assertNotRegex(source, r'onclick="[^"]*\$\{esc\(')

    def test_mini_app_inline_handlers_escape_javascript_arguments(self):
        self.assert_inline_handlers_use_js_arg("static/index.html")

    def test_admin_inline_handlers_escape_javascript_arguments(self):
        self.assert_inline_handlers_use_js_arg("static/admin.html")


if __name__ == "__main__":
    unittest.main()
