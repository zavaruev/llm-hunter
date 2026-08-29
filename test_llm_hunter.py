import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from ruamel.yaml import YAML

import llm_hunter


class TestLLMHunter(unittest.TestCase):

    def test_extract_content_plain_json(self):
        data = json.dumps({"choices": [{"message": {"content": "hello world"}}]})
        self.assertEqual(llm_hunter.extract_content(data), "hello world")

    def test_extract_content_null_message(self):
        data = json.dumps({"choices": [{"message": None}]})
        self.assertEqual(llm_hunter.extract_content(data), "")

    def test_extract_content_html_502(self):
        html = "<html><head><title>502 Bad Gateway</title></head><body>502 Bad Gateway</body></html>"
        self.assertEqual(llm_hunter.extract_content(html), "")

    def test_extract_content_sse_stream(self):
        sse = 'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\ndata: {"choices":[{"delta":{"content":" world"}}]}'
        self.assertEqual(llm_hunter.extract_content(sse), "Hello world")

    def test_yaml_config_update(self):
        with TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.yaml"
            cfg_path.write_text("# Comment line\nmodel:\n  default: old-model # trailing comment\n")

            original_path = llm_hunter.CONFIG_PATH
            try:
                llm_hunter.CONFIG_PATH = cfg_path
                self.assertEqual(llm_hunter.current_default(), "old-model")

                success = llm_hunter.set_default("omniroute/hy3-free")
                self.assertTrue(success)

                self.assertEqual(llm_hunter.current_default(), "omniroute/hy3-free")
                content = cfg_path.read_text()
                self.assertIn("# Comment line", content)
                self.assertIn("# trailing comment", content)
            finally:
                llm_hunter.CONFIG_PATH = original_path


if __name__ == "__main__":
    unittest.main()
