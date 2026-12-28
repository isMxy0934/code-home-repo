"""验证上手引导命令：./wf init、./wf demo（沙盒与 --setup）及空白仓库 ./wf doctor。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from _fast_cli import run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow import bootstrap, core  # noqa: E402
from workflow.workspace import Workspace  # noqa: E402


def git(path, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", *args],
        text=True, env=env,
    ).strip()


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "clean-home"
        self.root.mkdir()
        for item in ("AGENTS.md", "README.md", ".gitignore", "wf", ".agents", "docs", "examples", "packs", "scripts", "site"):
            src = ROOT / item
            if src.is_dir():
                shutil.copytree(src, self.root / item, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(src, self.root / item)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        self.env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def run_wf(self, *args, payload=None, code=0, env=None):
        p = run_wf(
            self.root, args, payload=payload, cwd=self.root,
            env=dict(self.env, **(env or {})), timeout=20,
        )
        self.assertEqual(p.returncode, code, (args, p.stdout[:1500], p.stderr))
        self.assertEqual(p.stderr, "")
        obj = json.loads(p.stdout)
        self.assertEqual(obj["ok"], code == 0)
        return obj

    def test_empty_workspace_doctor_and_demo_sandbox_zero_side_effects(self):
        doc = self.run_wf("doctor")
        self.assertIsNone(doc["work"])
        self.assertEqual(doc["result"]["mode"], "framework-only")
        self.assertEqual(doc["result"]["works"], [])
        self.assertTrue(doc["result"]["python"])
        self.assertTrue(doc["result"]["next_steps"])
        self.assertFalse((self.root / "work").exists())

        demo = self.run_wf("demo")
        res = demo["result"]
        self.assertEqual(res["mode"], "sandbox")
        self.assertTrue(res["isolated"])
        self.assertEqual(res["highlights"]["first_verify"]["status"], "fail")
        self.assertEqual(res["highlights"]["second_verify"]["status"], "pass")
        self.assertEqual(res["highlights"]["rate_delta"], -0.015)
        self.assertEqual(res["highlights"]["final_status"], "done")
        self.assertEqual(len(res["steps"]), 6)
        self.assertFalse((self.root / "work").exists())
        self.assertFalse((self.root / ".local").exists())

    def test_demo_setup_doctor_strict_and_offline_replay_walkthrough(self):
        preview = self.run_wf("demo", "--setup", "--dry-run")
        self.assertTrue(preview["dry_run"])
        self.assertFalse((self.root / "work/demo").exists())

        setup = self.run_wf("demo", "--setup")
        self.assertEqual(setup["work"], "demo")
        self.assertTrue((self.root / "work/demo/config/replays/synthetic-scope.json").is_file())

        # 重复 setup 绝不覆盖已有数据
        dup = self.run_wf("demo", "--setup", code=3)
        self.assertEqual(dup["error"]["code"], "CONFLICT")

        # doctor --strict 必须 0 错误 0 警告
        doc = self.run_wf("--work", "demo", "doctor", "--strict")
        self.assertEqual(doc["result"]["project"]["errors"], [])
        self.assertEqual(doc["result"]["project"]["warnings"], [])

        # 使用落盘的 work/demo 直接跑通离线回测示例
        c = self.run_wf(
            "--work", "demo", "case", "create", "--repo", "backend", "--tag", "scope", "--title", "Scope 超时比例", "--input", "-",
            payload=json.dumps({
                "body": "统计超时比例",
                "rules": {"metric": "scope_timeout", "snapshot": "sample-v1", "min_samples": 100, "max_rate": 0.02},
            }),
        )["result"]["id"]
        self.run_wf("--work", "demo", "case", "publish", c, "--rev", "1")
        self.run_wf("--work", "demo", "case", "suite", "scope-demo", "--case", f"{c}@1")
        t = self.run_wf(
            "--work", "demo", "task", "create", "--repo", "backend", "--type", "replay",
            "--title", "回测", "--candidate", "second", "--link", f"{c}@1", "--acceptance", "低于 2%",
        )["result"]["id"]
        self.run_wf("--work", "demo", "task", "advance", t, "--stage", "verifying", "--rev", "1")
        v = self.run_wf(
            "--work", "demo", "verify", "run", "--task", t, "--baseline", "base",
            "--dataset", "synthetic-scope", "--config", "synthetic-v1", "--suite", "scope-demo@1",
        )["result"]
        self.assertEqual(v["status"], "pass")

    def test_init_placeholder_and_repo_autodetect_and_guards(self):
        missing_name = self.run_wf("init", code=2)
        self.assertEqual(missing_name["error"]["code"], "INVALID_INPUT")
        self.assertIn("工作空间（Work）", missing_name["error"]["message"])

        dry = self.run_wf("init", "starter", "--dry-run")
        self.assertTrue(dry["dry_run"])
        self.assertIn("工作空间（Work）", dry["result"]["note"])
        self.assertFalse((self.root / "work/starter").exists())

        created = self.run_wf("init", "starter")
        self.assertEqual(created["work"], "starter")
        self.assertTrue(created["warnings"])
        doc = self.run_wf("--work", "starter", "doctor", "--strict")
        self.assertEqual(doc["result"]["project"]["errors"], [])
        self.assertEqual(doc["result"]["project"]["warnings"], [])

        # 构造两个真实本地 Git 仓测试自动探测
        src = self.base / "repos"
        java_repo, ts_repo = src / "order-service", src / "portal-web"
        java_remote, ts_remote = self.base / "order.git", self.base / "portal.git"
        for repo, remote, branch, files in (
            (java_repo, java_remote, "main", {"pom.xml": "<project/>", "AGENTS.md": "# Guide\n"}),
            (ts_repo, ts_remote, "develop", {"tsconfig.json": "{}", "README.md": "# Portal\n"}),
        ):
            repo.mkdir(parents=True)
            git(self.base, "init", "-q", "--bare", "-b", branch, remote)
            git(self.base, "init", "-q", "-b", branch, repo)
            for fname, body in files.items():
                (repo / fname).write_text(body, encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "init")
            git(repo, "remote", "add", "origin", str(remote))
            git(repo, "push", "-q", "origin", branch)
            git(repo, "remote", "set-head", "origin", "-a")

        inited = self.run_wf(
            "init", "my-app",
            "--repo-path", f"backend={java_repo}",
            "--ref-path", f"web={ts_repo}",
        )
        self.assertEqual(inited["work"], "my-app")
        self.assertEqual(inited["warnings"], [])
        manifest = json.loads((self.root / "work/my-app/config/repos.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["baseDir"], str(src))
        by_alias = {r["alias"]: r for r in manifest["repos"]}
        self.assertEqual(by_alias["backend"]["stack"], "Java")
        self.assertEqual(by_alias["backend"]["mode"], "active")
        self.assertEqual(by_alias["backend"]["defaultBranch"], "main")
        self.assertEqual(by_alias["backend"]["contextFiles"], ["AGENTS.md"])
        self.assertEqual(by_alias["web"]["stack"], "TypeScript")
        self.assertEqual(by_alias["web"]["mode"], "reference")
        self.assertEqual(by_alias["web"]["defaultBranch"], "develop")
        self.assertEqual(by_alias["web"]["contextFiles"], ["README.md"])

        # 本机 doctor 校验真实仓库必须 0 error
        local_doc = self.run_wf("--work", "my-app", "doctor", "--local")
        self.assertEqual(local_doc["result"]["project"]["errors"], [])

        # 反例校验：重复初始化、不存在路径、相对 worktree-dir、重复别名
        self.assertEqual(self.run_wf("init", "my-app", code=3)["error"]["code"], "CONFLICT")
        self.assertEqual(self.run_wf("init", "bad1", "--repo-path", str(self.base / "missing"), code=2)["error"]["code"], "NOT_FOUND")
        self.assertEqual(self.run_wf("init", "bad2", "--worktree-dir", "relative/wt", code=2)["error"]["code"], "INVALID_INPUT")
        self.assertEqual(
            self.run_wf("init", "bad3", "--repo-path", f"api={java_repo}", "--ref-path", f"api={ts_repo}", code=2)["error"]["code"],
            "INVALID_INPUT",
        )

    def test_midrun_failure_leaves_no_partial_config_and_allows_retry(self):
        from unittest.mock import patch

        # 场景 A：全新目录原子发布中途失败（os.replace 抛 OSError）→ 不留半成品目录且可安全重试
        with patch.object(bootstrap, "ROOT", self.root), patch.object(core, "ROOT", self.root), \
             patch("workflow.workspace.ROOT", self.root):
            args = type("Args", (), dict(name="retry-ok", work=None, repo_path=[], ref_path=[],
                                         worktree_dir=None, dry_run=False))()
            with patch.object(bootstrap.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    bootstrap.init_work(Workspace(), args, [])
            self.assertFalse((self.root / "work/retry-ok").exists())
            self.assertEqual(list((self.root / "work").glob(".retry-ok.init-*")), [])
            out = bootstrap.init_work(Workspace(), args, [])
            self.assertEqual(out["work"], "retry-ok")
            self.assertTrue((self.root / "work/retry-ok/config/work.json").is_file())

            # 场景 B：预存在空壳目录中途 publish 失败 → 精准回滚新建文件，保留原有用户文件，且可安全重试
            pre = self.root / "work/pre-dir"
            pre.mkdir(parents=True)
            keep = pre / "notes.txt"
            keep.write_text("user-owned", encoding="utf-8")
            real_publish = bootstrap.publish
            calls = [0]

            def flaky_publish(path, body, before=None):
                calls[0] += 1
                if calls[0] == 2:
                    raise OSError("write interrupted")
                return real_publish(path, body, before)

            args2 = type("Args", (), dict(name="pre-dir", work=None, repo_path=[], ref_path=[],
                                          worktree_dir=None, dry_run=False))()
            with patch.object(bootstrap, "publish", side_effect=flaky_publish):
                with self.assertRaises(OSError):
                    bootstrap.init_work(Workspace(), args2, [])
            self.assertTrue(keep.is_file())
            self.assertFalse((pre / "config/repos.json").exists())
            self.assertFalse((pre / "config/work.json").exists())
            out2 = bootstrap.init_work(Workspace(), args2, [])
            self.assertEqual(out2["work"], "pre-dir")
            self.assertTrue((pre / "config/work.json").is_file())
            self.assertEqual(keep.read_text(encoding="utf-8"), "user-owned")

    def test_demo_files_escape_special_path_characters_in_json(self):
        from unittest.mock import patch

        weird_root = Path(r'/tmp/home-"quoted"\repo')
        with patch.object(bootstrap, "ROOT", self.root):
            files = bootstrap._demo_files(weird_root, "demo")
        parsed = json.loads(files["work/demo/config/repos.json"])
        self.assertEqual(parsed["baseDir"], f"{weird_root}/examples/demo/repos")
        self.assertEqual(parsed["repos"][0]["path"], f"{weird_root}/examples/demo/repos/demo-backend")

    def test_init_local_origin_and_closed_loop_turnkey_ready(self):
        repo_dir = self.base / "sandbox-game"
        repo_dir.mkdir()
        # 1) --dry-run 不落盘也不动目标目录
        dry = self.run_wf(
            "init", "game-lab", "--repo-path", str(repo_dir),
            "--local-origin", "--closed-loop", "auto-dev",
            "--protected-path", ".github/*", "--dry-run",
        )
        self.assertTrue(dry["ok"])
        self.assertFalse((repo_dir / ".git").exists())
        self.assertFalse((self.root / "work/game-lab").exists())
        self.assertIn("work/game-lab/config/workflow.json", dry["result"]["files"])
        self.assertIn("work/game-lab/env/sandbox-game/local/test.sh", dry["result"]["files"])

        # 2) 正式执行：自动初始化 git、本地裸远端、main 与 auto-dev 分支、workflow.json 与可执行 test.sh
        real = self.run_wf(
            "init", "game-lab", "--repo-path", str(repo_dir),
            "--local-origin", "--closed-loop", "auto-dev",
            "--protected-path", ".github/*",
        )
        self.assertTrue(real["ok"], real)
        runner = self.root / "work/game-lab/env/sandbox-game/local/test.sh"
        self.assertTrue(runner.is_file() and os.access(runner, os.X_OK))
        bare = self.root / ".local/remotes/game-lab/sandbox-game.git"
        self.assertTrue(bare.is_dir())
        # 3) context 与 doctor --local --strict 一步全绿（0 errors, 0 warnings）
        ctx = self.run_wf("--work", "game-lab", "context")
        self.assertEqual(ctx["result"]["autonomy"], {
            "mode": "closed-loop",
            "target_branch": "auto-dev",
            "protected_paths": [".github/*"],
        })
        doc = self.run_wf("--work", "game-lab", "doctor", "--local", "--strict")
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["result"]["project"]["errors"], [])
        self.assertEqual(doc["result"]["project"]["warnings"], [])

        # 4) --closed-loop 禁止指定默认分支或 media Pack
        bad_dir = self.base / "bad-game"
        bad_dir.mkdir()
        bad_branch = self.run_wf("init", "bad-lab", "--repo-path", str(bad_dir), "--local-origin", "--closed-loop", "main", code=2)
        self.assertEqual(bad_branch["error"]["code"], "INVALID_DATA")
        if (ROOT / "packs/media/workflow.json").is_file():
            bad_media = self.run_wf("init", "bad-media", "--pack", "media", "--no-repo", "--closed-loop", "auto-dev", code=2)
            self.assertEqual(bad_media["error"]["code"], "INVALID_DATA")


if __name__ == "__main__":
    unittest.main()
