from pathlib import Path
import ast
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_node(name):
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"Function not found: {name}")


class AIRoutingRegressionTests(unittest.TestCase):
    def test_gemini_candidate_list_is_initialized_inside_provider_chain(self):
        node = function_node("_call_gemini_raw_impl")
        assigned_names = {
            target.id
            for child in ast.walk(node)
            if isinstance(child, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
            for target in (
                child.targets if isinstance(child, ast.Assign)
                else [child.target]
            )
            if isinstance(target, ast.Name)
        }
        self.assertIn("models", assigned_names)
        self.assertIn("models = _model_candidates()", SOURCE)

    def test_proxyapi_uses_configured_model_for_text_and_vision(self):
        node = function_node("_proxyapi_targets")
        source = ast.get_source_segment(SOURCE, node)
        self.assertIn(
            "PROXYAPI_VISION_MODEL if has_image else PROXYAPI_TEXT_MODEL",
            source,
        )
        self.assertNotIn('model = "qwen/qwen3.5-flash-02-23"', source)

    def test_proxyapi_fallback_usage_is_counted_as_proxyapi_direct(self):
        node = function_node("_call_free_fallback")
        source = ast.get_source_segment(SOURCE, node)
        self.assertIn('if label.lower() == "proxyapi"', source)
        self.assertIn('f"ProxyAPI direct ({model})"', source)

    def test_single_service_blueprint_explicitly_disables_relay(self):
        render = (ROOT / "render.yaml").read_text(encoding="utf-8")
        self.assertIn("key: AI_RELAY_PRIMARY\\n        value: \"0\"", render)
        self.assertIn("key: PROXYAPI_PRIORITY\\n        value: \"0\"", render)
        self.assertNotIn("ai-relay-proxy-render", render)


if __name__ == "__main__":
    unittest.main()
