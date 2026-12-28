import ast
import re
import unittest
from pathlib import Path

import cf_board


ROOT = Path(__file__).resolve().parents[1]


class SearchNormalizationTests(unittest.TestCase):
    def test_nfkc_lowercase_and_hiragana_to_katakana(self):
        self.assertEqual(cf_board.normalize_for_search("ＡＢＣ ｶﾅ かな"), "abc カナ カナ")

    def test_snippet_uses_original_text_and_finds_normalized_query(self):
        source = "前置き " + ("あ" * 55) + " ＴＥＳＴかな " + ("後" * 55)
        snippet = cf_board._snippet(source, "testカナ")
        self.assertIn("ＴＥＳＴかな", snippet)
        self.assertTrue(snippet.startswith("…"))
        self.assertTrue(snippet.endswith("…"))
        self.assertNotIn("\n", cf_board._snippet("line1\nかな", "カナ"))


class ToolContractTests(unittest.TestCase):
    def test_worker_and_python_publish_same_tool_names(self):
        worker_source = (ROOT / "src/index.ts").read_text(encoding="utf-8")
        tools_block = worker_source.split("const TOOLS", 1)[1].split("] as const;", 1)[0]
        worker_names = set(re.findall(r'\bname:\s*"([a-z_]+)"', tools_block))

        python_tree = ast.parse((ROOT / "cf_server.py").read_text(encoding="utf-8"))
        python_names = {
            node.name
            for node in python_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "tool"
                for decorator in node.decorator_list
            )
        }

        self.assertEqual(worker_names, python_names)


if __name__ == "__main__":
    unittest.main()
