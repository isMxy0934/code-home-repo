"""验证剧本的固定版本和相对路径检查。"""
import json
import subprocess

from test_safeguards import strip_pack_skills, write
from test_workflow_cli import CLI, ROOT


class VerificationReferenceTests(CLI):
    def setUp(self):
        super().setUp()
        self.call("case", "suite", "smoke", "--case", self.case())
        self.scripts.joinpath("workflow.json").unlink()
        strip_pack_skills(self.root)
        write(self.root / "AGENTS.md", "# Home\n")
        write(self.root / "README.md", "# Home\n")
        write(self.root / ".agents/rules/core-workflow.md", "# Rules\n")
        write(self.root / ".agents/skills/wf-demo/SKILL.md",
              "---\nname: wf-demo\ndescription: Demo\n---\n")
        self.topic = self.home / "env/demo-backend-core/verification/demo"
        write(self.topic.parent / "README.md", "[Demo](demo/SKILL.md)\n")

    def errors(self, text):
        write(self.topic / "SKILL.md", text)
        proc = subprocess.run([ROOT / "scripts/doctor.py", "--root", self.root, "--json"],
                              capture_output=True, text=True, env=dict(self.env, WF_ALIASES="[]"))
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        return json.loads(proc.stdout)["errors"]

    def test_unknown_version_and_relative_helper(self):
        errors = self.errors("关联套件与用例：`smoke@999`。执行 `python3 ./helpers/ghost.py`。")
        self.assertEqual(len(errors), 2, errors)
        self.assertIn("套件版本未发布 smoke@999", str(errors))
        self.assertIn("辅助脚本 helpers/ghost.py", str(errors))

    def test_valid_refs_and_semver_dependency(self):
        write(self.topic / "helpers/check.py", "pass\n")
        self.assertEqual(self.errors("关联套件与用例：`smoke@1`。\n依赖 `react@18.2.0`、`node@20`、`react@19`。\n"
                                     "执行 `./helpers/check.py`。"), [])
        self.assertIn("套件版本未发布 smoke@999", str(self.errors("仅用单项不能代表整个 `smoke@999` 通过。")))
