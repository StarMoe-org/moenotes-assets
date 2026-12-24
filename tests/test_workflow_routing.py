"""Tests for changed_regions language routing and release workflow syntax."""
import io
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from deploy import workflow_routing


class WorkflowRoutingTests(unittest.TestCase):
    def test_region_mapping_list_order_and_fallback(self):
        self.assertEqual(workflow_routing.resolve_languages("repository_dispatch", changed_regions=["hk-tw-mo"]),
                         ["zh-cn", "zh-tw"])
        self.assertEqual(workflow_routing.resolve_languages("repository_dispatch", changed_regions='["hk-tw-mo","jp"]'),
                         ["zh-cn", "zh-tw", "ja-jp"])
        self.assertEqual(workflow_routing.resolve_languages("repository_dispatch", changed_regions=["jp", "hk-tw-mo", "jp"]),
                         ["ja-jp", "zh-cn", "zh-tw"])
        self.assertEqual(workflow_routing.resolve_languages("repository_dispatch", changed_regions="en, kr"),
                         ["en-us", "ko-kr"])
        all_languages = list(workflow_routing.ALL_LANGUAGES)
        for value in (None, "", "[]", "null", ["unknown"], ["jp", "moon"], '["jp", 1]', "hk-tw-mo,unknown"):
            with self.subTest(value=value):
                self.assertEqual(workflow_routing.resolve_languages("repository_dispatch", changed_regions=value),
                                 all_languages)

    def test_workflow_dispatch_keeps_explicit_languages(self):
        self.assertEqual(workflow_routing.resolve_languages("workflow_dispatch", "ko-kr,zh-cn"),
                         ["ko-kr", "zh-cn"])
        self.assertEqual(workflow_routing.resolve_languages("workflow_dispatch", "ja-jp,ja-jp"),
                         ["ja-jp"])
        self.assertEqual(workflow_routing.resolve_languages("workflow_dispatch", ""),
                         list(workflow_routing.ALL_LANGUAGES))
        with self.assertRaises(ValueError):
            workflow_routing.resolve_languages("workflow_dispatch", "unknown")

    def test_cli_and_workflow_yaml(self):
        import yaml
        output = io.StringIO()
        with redirect_stdout(output):
            code = workflow_routing.main(["--event", "repository_dispatch", "--changed-regions", '["en"]'])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().strip(), "en-us")

        workflow_path = Path(__file__).resolve().parents[1] / ".github/workflows/release-assets.yml"
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        inputs = workflow[True]["workflow_dispatch"]["inputs"]
        self.assertIn("force_player", inputs)
        self.assertFalse(inputs["force_player"]["default"])
        run_script = workflow["jobs"]["release"]["steps"][-1]["run"]
        self.assertIn("deploy.workflow_routing", run_script)
        self.assertIn("--force-player", run_script)
        import subprocess
        result = subprocess.run(["bash", "-n"], input=run_script.encode("utf-8"), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
