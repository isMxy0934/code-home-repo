"""验证 scripts/export_public.py 白名单导出、独有文件保护与隐私词写前强阻断。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/export_public.py"


class ExportPublicTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.src = self.base / "private-home"
        self.dst = self.base / "public-home"
        self.src.mkdir()
        (self.src / "AGENTS.md").write_text("# Home\n", encoding="utf-8")
        (self.src / "README.md").write_text("# Public README\n", encoding="utf-8")
        (self.src / ".gitignore").write_text(".DS_Store\n/.local/\n", encoding="utf-8")
        (self.src / "wf").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (self.src / "scripts/__pycache__").mkdir(parents=True)
        (self.src / "scripts/demo.py").write_text("print('clean')\n", encoding="utf-8")
        (self.src / "scripts/__pycache__/demo.cpython-314.pyc").write_bytes(b"\x00SECRET_IN_PYC")
        (self.src / "docs").mkdir(parents=True)
        (self.src / "docs/workflow.md").write_text("# Workflow\n", encoding="utf-8")
        (self.src / "docs/architecture-v6.md").write_text("# Draft TOP_SECRET\n", encoding="utf-8")
        (self.src / "packs/coding").mkdir(parents=True)
        (self.src / "packs/coding/workflow.json").write_text('{"schema":1,"pack":"coding"}\n', encoding="utf-8")
        (self.src / "packs/media").mkdir(parents=True)
        (self.src / "packs/media/workflow.json").write_text('{"schema":1,"pack":"media"}\n', encoding="utf-8")
        (self.src / "work/acme/config").mkdir(parents=True)
        (self.src / "work/acme/config/repos.json").write_text('{"secret":"TOP_SECRET"}\n', encoding="utf-8")
        (self.src / ".local/retro").mkdir(parents=True)
        (self.src / ".local/retro/events.jsonl").write_text('{"secret":"TOP_SECRET"}\n', encoding="utf-8")
        self.deny = self.base / "deny.txt"
        self.deny.write_text("# 私有敏感词\nTOP_SECRET\nre:secret_[0-9]+\n", encoding="utf-8")

    def run_export(self, *extra, code=0):
        p = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(self.dst), "--source", str(self.src), *extra],
            capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def test_whitelist_export_excludes_work_local_and_pycache_and_preserves_public_files(self):
        # 首次导出：自动生成带 /work/* 的 .gitignore 与 work/.gitkeep
        res = self.run_export("--deny-file", str(self.deny))
        self.assertTrue(res["ok"])
        self.assertTrue((self.dst / "README.md").is_file())
        self.assertTrue((self.dst / "scripts/demo.py").is_file())
        self.assertTrue((self.dst / "docs/workflow.md").is_file())
        self.assertTrue((self.dst / "packs/coding/workflow.json").is_file())
        self.assertTrue((self.dst / "packs/media/workflow.json").is_file(), "多领域公开仓应同时导出 packs/media")
        self.assertFalse((self.dst / "docs/architecture-v6.md").exists(), "草案 architecture-v6.md 不得导出到公开仓")
        self.assertTrue((self.dst / "work/.gitkeep").is_file())
        self.assertFalse((self.dst / "work/acme").exists())
        self.assertFalse((self.dst / ".local").exists())
        self.assertFalse((self.dst / "scripts/__pycache__").exists())
        self.assertIn("/work/*", (self.dst / ".gitignore").read_text(encoding="utf-8"))

        # 若目标公开仓遗留了旧版 architecture-v6.md，重新导出时必须自动清理
        (self.dst / "docs/architecture-v6.md").write_text("stale\n", encoding="utf-8")

        # 目标公开仓独有文件（LICENSE / .github / 自定义 .gitignore）再次同步不得被覆盖
        (self.dst / "LICENSE").write_text("MIT Custom\n", encoding="utf-8")
        (self.dst / ".github/workflows").mkdir(parents=True)
        (self.dst / ".github/workflows/pages.yml").write_text("name: Pages\n", encoding="utf-8")
        (self.dst / ".gitignore").write_text("/work/*\n!/work/.gitkeep\n# custom\n", encoding="utf-8")
        (self.src / "README.md").write_text("# Updated README\n", encoding="utf-8")

        res2 = self.run_export("--deny-file", str(self.deny))
        self.assertTrue(res2["ok"])
        self.assertTrue((self.dst / "packs/media/workflow.json").is_file())
        self.assertFalse((self.dst / "docs/architecture-v6.md").exists())
        self.assertEqual((self.dst / "README.md").read_text(encoding="utf-8"), "# Updated README\n")
        self.assertEqual((self.dst / "LICENSE").read_text(encoding="utf-8"), "MIT Custom\n")
        self.assertEqual((self.dst / ".github/workflows/pages.yml").read_text(encoding="utf-8"), "name: Pages\n")
        self.assertIn("# custom", (self.dst / ".gitignore").read_text(encoding="utf-8"))

    def test_deny_match_blocks_before_writing_target(self):
        (self.src / "README.md").write_text("Contains top_secret leak\n", encoding="utf-8")
        res = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "DENY_MATCH")
        self.assertFalse(self.dst.exists(), "命中禁用词时绝不能向目标目录写入任何文件")

        (self.src / "README.md").write_text("Regex secret_42 leak\n", encoding="utf-8")
        res2 = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(res2["error"], "DENY_MATCH")

    def test_dry_run_and_tracked_private_file_guard(self):
        dry = self.run_export("--deny-file", str(self.deny), "--dry-run")
        self.assertTrue(dry["dry_run"])
        self.assertFalse(self.dst.exists())

        # 若目标公开仓意外追踪了 work/ 下的私有文件，必须强阻断
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        self.dst.mkdir()
        subprocess.run(["git", "-C", str(self.dst), "init", "-qb", "main"], check=True, env=env)
        (self.dst / ".gitignore").write_text("/work/*\n!/work/.gitkeep\n", encoding="utf-8")
        (self.dst / "work").mkdir()
        (self.dst / "work/leak.md").write_text("private", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", "work/leak.md"], check=True, env=env)
        blocked = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(blocked["error"], "PRIVATE_TRACKED_IN_TARGET")
        self.assertIn("work/leak.md", blocked["files"])

    def test_builtin_deny_fallback_default_deny_file_and_git_fail_closed(self):
        # 1. 不传 --deny-file 时，内置本机路径与凭据规则仍必须阻断
        leaks = (
            "/" + "Users" + "/alice/project/secret",
            "-----BEGIN " + "PRIVATE KEY-----\nabc\n",
            "ghp_" + "A" * 24,
        )
        for sample in leaks:
            (self.src / "README.md").write_text(f"Leak: {sample}\n", encoding="utf-8")
            blocked = self.run_export(code=2)
            self.assertEqual(blocked["error"], "DENY_MATCH")
            self.assertFalse(self.dst.exists())

        # 2. 不传 --deny-file 时，若源仓库存在 .local/export-deny.txt 须自动加载
        (self.src / ".local/export-deny.txt").write_text("CORP_INTERNAL_CODE\n", encoding="utf-8")
        (self.src / "README.md").write_text("Contains corp_internal_code\n", encoding="utf-8")
        auto_blocked = self.run_export(code=2)
        self.assertEqual(auto_blocked["error"], "DENY_MATCH")
        self.assertFalse(self.dst.exists())
        (self.src / "README.md").write_text("# Clean Public README\n", encoding="utf-8")

        # 3. 目标目录含损坏 .git（git ls-files 失败）时必须 fail-closed 阻断且不写入文件
        self.dst.mkdir()
        (self.dst / ".git").write_text("gitdir: /nonexistent/broken/gitdir\n", encoding="utf-8")
        (self.dst / ".gitignore").write_text("/work/*\n!/work/.gitkeep\n", encoding="utf-8")
        git_blocked = self.run_export(code=2)
        self.assertEqual(git_blocked["error"], "TARGET_GIT_CHECK_FAILED")
        self.assertFalse((self.dst / "README.md").exists())


if __name__ == "__main__":
    unittest.main()
