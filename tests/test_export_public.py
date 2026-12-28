"""验证 scripts/export_public.py 白名单导出、独有文件保护、--ref 精确快照与隐私词写前强阻断。"""
import json
import os
from pathlib import Path
import stat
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
        wf_path = self.src / "wf"
        wf_path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(wf_path, 0o755)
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
        (self.src / "packs/training").mkdir(parents=True)
        (self.src / "packs/training/workflow.json").write_text('{"schema":1,"pack":"training"}\n', encoding="utf-8")
        (self.src / "packs/general").mkdir(parents=True)
        (self.src / "packs/general/workflow.json").write_text('{"schema":1,"pack":"general"}\n', encoding="utf-8")
        (self.src / "packs/private-extra").mkdir(parents=True)
        (self.src / "packs/private-extra/workflow.json").write_text('{"schema":1,"pack":"private-extra"}\n', encoding="utf-8")
        (self.src / "work/acme/config").mkdir(parents=True)
        (self.src / "work/acme/config/repos.json").write_text('{"secret":"TOP_SECRET"}\n', encoding="utf-8")
        (self.src / ".local/retro").mkdir(parents=True)
        (self.src / ".local/retro/events.jsonl").write_text('{"secret":"TOP_SECRET"}\n', encoding="utf-8")
        self.deny = self.base / "deny.txt"
        self.deny.write_text("# 私有敏感词\nTOP_SECRET\nre:secret_[0-9]+\n", encoding="utf-8")

    def run_export(self, *extra, code=0, expect_json=True):
        p = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(self.dst), "--source", str(self.src), *extra],
            capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return json.loads(p.stdout) if expect_json else (p.stdout, p.stderr)

    def _init_src_git(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        subprocess.run(["git", "-C", str(self.src), "init", "-qb", "main"], check=True, env=env)
        subprocess.run(["git", "-C", str(self.src), "add", "."], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(self.src), "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", "commit", "-qm", "v1"],
            check=True, env=env,
        )
        sha = subprocess.check_output(
            ["git", "-C", str(self.src), "rev-parse", "HEAD"], text=True, env=env,
        ).strip()
        subprocess.run(
            ["git", "-C", str(self.src), "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "tag.gpgsign=false", "tag", "-a", "v1.0.0", "-m", "Release v1.0.0"],
            check=True, env=env,
        )
        return env, sha

    def test_whitelist_export_excludes_work_local_and_pycache_and_preserves_public_files(self):
        # 首次导出：自动生成带 /work/* 与 /.local/ 的 .gitignore 与 work/.gitkeep
        res = self.run_export("--deny-file", str(self.deny))
        self.assertTrue(res["ok"])
        self.assertEqual(res["packs"], ["coding", "general"])
        self.assertTrue((self.dst / "README.md").is_file())
        self.assertTrue((self.dst / "scripts/demo.py").is_file())
        self.assertTrue((self.dst / "docs/workflow.md").is_file())
        self.assertTrue((self.dst / "packs/coding/workflow.json").is_file())
        self.assertTrue((self.dst / "packs/general/workflow.json").is_file())
        for excluded_pack in ("media", "training", "private-extra"):
            self.assertFalse(
                (self.dst / "packs" / excluded_pack).exists(),
                f"公开仓仅允许导出 coding/general Pack，不应导出 packs/{excluded_pack}",
            )
        self.assertFalse((self.dst / "docs/architecture-v6.md").exists(), "草案 architecture-v6.md 不得导出到公开仓")
        self.assertTrue((self.dst / "work/.gitkeep").is_file())
        self.assertFalse((self.dst / "work/acme").exists())
        self.assertFalse((self.dst / ".local").exists())
        self.assertFalse((self.dst / "scripts/__pycache__").exists())
        gi_text = (self.dst / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/work/*", gi_text)
        self.assertIn("/.local/", gi_text)

        # 若目标公开仓遗留了旧版 architecture-v6.md 或旧 packs/media/，重新导出时必须自动清理
        (self.dst / "docs/architecture-v6.md").write_text("stale\n", encoding="utf-8")
        (self.dst / "packs/media").mkdir(parents=True)
        (self.dst / "packs/media/workflow.json").write_text('{"stale":true}\n', encoding="utf-8")

        # 目标公开仓独有文件（LICENSE / .github / 自定义 .gitignore）再次同步不得被覆盖
        (self.dst / "LICENSE").write_text("MIT Custom\n", encoding="utf-8")
        (self.dst / ".github/workflows").mkdir(parents=True)
        (self.dst / ".github/workflows/pages.yml").write_text("name: Pages\n", encoding="utf-8")
        (self.dst / ".gitignore").write_text("/.local/\n/work/*\n!/work/.gitkeep\n# custom\n", encoding="utf-8")
        (self.src / "README.md").write_text("# Updated README\n", encoding="utf-8")

        res2 = self.run_export("--deny-file", str(self.deny))
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["packs"], ["coding", "general"])
        self.assertTrue((self.dst / "packs/coding/workflow.json").is_file())
        self.assertTrue((self.dst / "packs/general/workflow.json").is_file())
        self.assertFalse((self.dst / "packs/media").exists(), "目标仓残留旧 packs/media 必须被自动清理")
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
        self.assertEqual(dry["packs"], ["coding", "general"])
        self.assertFalse(self.dst.exists())

        # 若目标公开仓意外追踪了 work/ 下的私有文件，必须强阻断
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        self.dst.mkdir()
        subprocess.run(["git", "-C", str(self.dst), "init", "-qb", "main"], check=True, env=env)
        (self.dst / ".gitignore").write_text("/.local/\n/work/*\n!/work/.gitkeep\n", encoding="utf-8")
        (self.dst / "work").mkdir()
        (self.dst / "work/leak.md").write_text("private", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", "work/leak.md"], check=True, env=env)
        blocked = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(blocked["error"], "PRIVATE_TRACKED_IN_TARGET")
        self.assertIn("work/leak.md", blocked["files"])

    def test_gitignore_requires_both_work_and_local_rules(self):
        self.dst.mkdir()
        # 1. 仅含 /work/* 缺少 /.local/（含注释掉的 /.local/ 仍必须阻断）
        (self.dst / ".gitignore").write_text("# /.local/\n/work/*\n!/work/.gitkeep\n", encoding="utf-8")
        blocked_local = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(blocked_local["error"], "MISSING_LOCAL_IGNORE")
        self.assertFalse((self.dst / "README.md").exists())

        # 2. 仅含 /.local/ 缺少 /work/* 必须阻断
        (self.dst / ".gitignore").write_text("/.local/\n# /work/*\n", encoding="utf-8")
        blocked_work = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(blocked_work["error"], "MISSING_WORK_IGNORE")
        self.assertFalse((self.dst / "README.md").exists())

    def test_export_by_ref_exports_exact_tag_snapshot_and_ignores_dirty_worktree(self):
        env, v1_sha = self._init_src_git()
        # 在 v1.0.0 之后继续提交 v1.1.0，并在工作区留下脏改动（甚至含禁用词）与未跟踪文件
        (self.src / "README.md").write_text("# v1.1.0 README\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.src), "add", "README.md"], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(self.src), "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", "commit", "-qm", "v1.1"],
            check=True, env=env,
        )
        (self.src / "README.md").write_text("DIRTY TOP_SECRET UNCOMMITTED\n", encoding="utf-8")
        (self.src / "scripts/dirty_untracked.py").write_text("print('dirty')\n", encoding="utf-8")

        # 1. --ref + --dry-run 返回精确 source_ref 与 source_commit，不落盘
        dry = self.run_export("--ref", "v1.0.0", "--deny-file", str(self.deny), "--dry-run")
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["source_ref"], "v1.0.0")
        self.assertEqual(dry["source_commit"], v1_sha)
        self.assertFalse(self.dst.exists())

        # 2. --ref 实际导出严格等于 v1.0.0 快照（忽略脏工作区和后续提交），且保留可执行位
        res = self.run_export("--ref", "v1.0.0", "--deny-file", str(self.deny))
        self.assertTrue(res["ok"])
        self.assertEqual(res["source_ref"], "v1.0.0")
        self.assertEqual(res["source_commit"], v1_sha)
        self.assertEqual((self.dst / "README.md").read_text(encoding="utf-8"), "# Public README\n")
        self.assertFalse((self.dst / "scripts/dirty_untracked.py").exists())
        self.assertTrue(bool(os.stat(self.dst / "wf").st_mode & stat.S_IXUSR), "wf 应保留可执行权限")

        # 3. 使用 --ref 时仍自动加载源仓库本机 .local/export-deny.txt
        (self.src / ".local/export-deny.txt").write_text("Public README\n", encoding="utf-8")
        blocked = self.run_export("--ref", "v1.0.0", code=2)
        self.assertEqual(blocked["error"], "DENY_MATCH")
        (self.src / ".local/export-deny.txt").unlink()

        # 4. 不存在或非法的 ref 必须报错阻断
        for bad_ref in ("v9.9.9-missing", "--all", "bad ref", ""):
            _, stderr = self.run_export(f"--ref={bad_ref}", "--deny-file", str(self.deny), code=2, expect_json=False)
            self.assertIn("错误", stderr)

    def test_builtin_deny_fallback_default_deny_file_and_git_fail_closed(self):
        # 1. 不传 --deny-file 时，内置本机路径（含 Linux /home/）与凭据规则仍必须阻断
        leaks = (
            "/" + "Users" + "/alice/project/secret",
            "/" + "home" + "/alice/project/secret",
            "-----BEGIN " + "PRIVATE KEY-----\nabc\n",
            "ghp_" + "A" * 24,
        )
        for sample in leaks:
            (self.src / "README.md").write_text(f"Leak: {sample}\n", encoding="utf-8")
            blocked = self.run_export(code=2)
            self.assertEqual(blocked["error"], "DENY_MATCH")
            self.assertFalse(self.dst.exists())

        # 2. 即使显式传了额外 --deny-file，默认 .local/export-deny.txt 仍必须合并生效；仅 --no-default-deny 可跳过
        (self.src / ".local/export-deny.txt").write_text("CORP_INTERNAL_CODE\n", encoding="utf-8")
        (self.src / "README.md").write_text("Contains corp_internal_code\n", encoding="utf-8")
        auto_blocked = self.run_export("--deny-file", str(self.deny), code=2)
        self.assertEqual(auto_blocked["error"], "DENY_MATCH")
        self.assertFalse(self.dst.exists())
        skip_default = self.run_export("--deny-file", str(self.deny), "--no-default-deny", "--dry-run")
        self.assertTrue(skip_default["ok"])
        (self.src / "README.md").write_text("# Clean Public README\n", encoding="utf-8")

        # 2b. 首次导出源 .gitignore 若含禁用词必须阻断写盘
        orig_gi = (self.src / ".gitignore").read_text(encoding="utf-8")
        (self.src / ".gitignore").write_text(orig_gi + "# corp_internal_code\n", encoding="utf-8")
        gi_blocked = self.run_export(code=2)
        self.assertEqual(gi_blocked["error"], "DENY_MATCH")
        self.assertFalse(self.dst.exists())
        (self.src / ".gitignore").write_text(orig_gi, encoding="utf-8")

        # 2c. 目标顶层白名单路径为软链接时，无论 --dry-run 还是正式导出都必须拒绝
        outside = self.base / "outside-target"
        outside.mkdir()
        self.dst.mkdir()
        (self.dst / ".gitignore").write_text("/.local/\n/work/*\n!/work/.gitkeep\n", encoding="utf-8")
        (self.dst / "README.md").symlink_to(outside / "escape.md")
        _, err_sym_dry = self.run_export("--dry-run", code=2, expect_json=False)
        self.assertIn("软链接", err_sym_dry)
        _, err_sym = self.run_export(code=2, expect_json=False)
        self.assertIn("软链接", err_sym)
        self.assertFalse((outside / "escape.md").exists())
        (self.dst / "README.md").unlink()

        # 3. 目标目录含损坏 .git（git ls-files 失败）时必须 fail-closed 阻断且不写入文件
        (self.dst / ".git").write_text("gitdir: /nonexistent/broken/gitdir\n", encoding="utf-8")
        git_blocked = self.run_export(code=2)
        self.assertEqual(git_blocked["error"], "TARGET_GIT_CHECK_FAILED")
        self.assertFalse((self.dst / "README.md").exists())


if __name__ == "__main__":
    unittest.main()
