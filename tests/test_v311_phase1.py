"""V3.1.1 Phase 1 回归测试：doctor.py 干净检出与验证剧本引用校验。"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_safeguards import Sandbox, strip_pack_skills, write  # noqa: E402


class DoctorPhase1Tests(Sandbox):
    def setUp(self):
        super().setUp()
        (self.scripts / "workflow.json").unlink(missing_ok=True)
        strip_pack_skills(self.home)
        write(self.home / "AGENTS.md", "# Home Repo\n通过 `./wf repo list` 查询仓库。\n")
        write(self.home / "README.md", "见 [入口](AGENTS.md) 和 `wf-demo`")
        write(self.home / ".agents/skills/wf-demo/SKILL.md",
              "---\nname: wf-demo\ndescription: 演示\n---\n`./scripts/worktree.sh`")
        write(self.home / ".agents/rules/core-workflow.md", "规则")

    def doctor(self, *args, ok=True):
        result = self.command(ROOT / "scripts/doctor.py", "--root", self.home, "--json", *args, ok=ok)
        return json.loads(result.stdout)

    def test_clean_checkout_runtime_logs_semver_and_pycache(self):
        """全新检出忽略 work/.../env/.../logs/、不误报 semver、忽略 helpers/__pycache__，仍捕获非法 scripts/logs 路径。"""
        vdir = self.home / "work" / self.WORK / "env/demo/verification"
        write(vdir / "README.md", "# 验证索引\n- [demo-feat](demo-feat/SKILL.md)\n")
        write(vdir / "demo-feat/SKILL.md",
              f"# Demo\n检查 `work/{self.WORK}/env/demo/local/logs/core.json`，依赖 `react-router@6.0.0`，脚本 `helpers/ok.py`。\n")
        write(vdir / "demo-feat/helpers/ok.py", "print('ok')\n")
        write(vdir / "demo-feat/helpers/__pycache__/ok.cpython-314.pyc", "bin")
        self.assertFalse((self.home / "work" / self.WORK / "env/demo/local/logs/core.json").exists())
        report = self.doctor("--strict")
        self.assertEqual(report["errors"], [])
        # 非 env 运行时目录的缺失路径仍须报错
        write(vdir / "demo-feat/SKILL.md", "# Demo\n检查 `scripts/logs/missing.json`。\n")
        self.assertIn("scripts/logs/missing.json", str(self.doctor(ok=False)["errors"]))

    def test_missing_suite_single_word_suite_and_missing_helper_are_reported(self):
        """验证剧本引用不存在的套件（含单单词套件）或不存在的 helpers 脚本时，doctor 必须报错。"""
        vdir = self.home / "work" / self.WORK / "env/demo/verification"
        write(vdir / "README.md", "# 验证索引\n- [demo-feat](demo-feat/SKILL.md)\n")
        write(vdir / "demo-feat/SKILL.md",
              "# Demo\n关联套件 `missing-suite@2` 与 `--suite smoke@1`，运行 `helpers/ghost_helper.py`。\n")
        errors = str(self.doctor(ok=False)["errors"])
        self.assertIn("missing-suite@2", errors)
        self.assertIn("smoke@1", errors)
        self.assertIn("ghost_helper.py", errors)

    def test_doctor_warns_actionable_fix_when_active_repo_missing_test_phases(self):
        """active git 仓未声明 testPhases 时，doctor 告警须明确说明 delivery 影响与补齐路径。"""
        cfg_path = self.home / "work" / self.WORK / "config/repos.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["repos"][0].pop("testPhases", None)
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        report = self.doctor()
        joined = "\n".join(report["warnings"])
        self.assertIn("未声明 testPhases", joined)
        self.assertIn("delivery", joined)
        self.assertIn("local/test.sh", joined)


if __name__ == "__main__":
    unittest.main()
