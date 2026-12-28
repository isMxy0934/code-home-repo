"""针对系统体检 P0/P1 修复的专项回归测试：共享门禁锁、嵌套缓存清理、熔断防绕过与显式终态锁。"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from _fast_cli import clone_git_fixture, run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def _git_env():
    return dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True, text=True, env=_git_env(), check=True,
    ).stdout.strip()


def _init_repo_with_remote(base, name="demo-repo"):
    remote = base / f"{name}.git"
    subprocess.run(["git", "init", "--bare", "-qb", "main", str(remote)], check=True, env=_git_env())
    repo = base / name
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n", encoding="utf-8")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
         "commit", "-qm", "init")
    _git(repo, "push", "-qu", "origin", "main")
    return repo, remote


class AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        for rel in ("AGENTS.md", "README.md", "wf"):
            shutil.copy2(ROOT / rel, self.home / rel)
        for folder in (".agents", "docs", "packs", "scripts", "site"):
            shutil.copytree(ROOT / folder, self.home / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.repo, self.remote = _init_repo_with_remote(self.base)
        self.wt_base = self.base / "worktrees"
        self.wt_base.mkdir()
        cfg = self.home / "work/acme/config"
        cfg.mkdir(parents=True)
        (cfg / "work.json").write_text(json.dumps({
            "schema": 1, "name": "acme", "rev": 1, "repos": ["app"], "status": "active", "pack": "coding",
        }), encoding="utf-8")
        (cfg / "repos.json").write_text(json.dumps({
            "baseDir": str(self.base),
            "worktreeBaseDir": str(self.wt_base),
            "branchPolicy": {"style": "kebab-case"},
            "repos": [{
                "alias": "app",
                "name": "demo-repo",
                "path": str(self.repo),
                "remote": str(self.remote),
                "defaultBranch": "main",
                "mode": "active",
                "contextFiles": ["README.md"],
                "testPhases": ["unit"],
            }],
        }), encoding="utf-8")
        runner = self.home / "work/acme/env/demo-repo/local/test.sh"
        runner.parent.mkdir(parents=True)
        runner.write_text('#!/usr/bin/env bash\nprintf \'{"unit": 3}\\n\' > "$HOME_TEST_RESULTS"\n', encoding="utf-8")
        os.chmod(runner, 0o755)
        self.env = dict(_git_env(), WF_WORK="acme")

    def _run_wf(self, *args, code=0):
        p = run_wf(self.home, ["--work", "acme", *args], cwd=self.home, env=self.env, timeout=20)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def test_gate_check_uses_shared_lock_and_allows_concurrent_readers(self):
        # 在独立 worktree 运行一次 gate run，再持 LOCK_SH 并发跑 gate check 应通过；持 LOCK_EX 应被拒
        wt = self.wt_base / "demo-repo/feat-lock"
        _git(self.repo, "worktree", "add", "-qb", "feat-lock", str(wt), "origin/main")
        gate_script = self.home / "scripts/gate.py"
        p_run = subprocess.run(
            [sys.executable, "-B", str(gate_script), "run", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_run.returncode, 0, (p_run.stdout, p_run.stderr))

        lock_key = hashlib.sha256(os.fsencode(wt.resolve())).hexdigest()
        lock_file = self.home / ".local/test-gates/acme" / f"{lock_key}.lock"
        with lock_file.open("a") as sh_lock:
            fcntl.flock(sh_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            p_chk = subprocess.run(
                [sys.executable, "-B", str(gate_script), "check", "app", str(wt)],
                cwd=self.home, capture_output=True, text=True, env=self.env,
            )
            self.assertEqual(p_chk.returncode, 0, f"共享锁不应阻塞只读 gate check: {p_chk.stderr}")

        with lock_file.open("a") as ex_lock:
            fcntl.flock(ex_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            p_blocked = subprocess.run(
                [sys.executable, "-B", str(gate_script), "check", "app", str(wt)],
                cwd=self.home, capture_output=True, text=True, env=self.env,
            )
            self.assertNotEqual(p_blocked.returncode, 0, "写入排他锁期间应拒绝 gate check")

    def test_worktree_remove_exempts_nested_pycache_but_rejects_symlink(self):
        wt = self.wt_base / "demo-repo/feat-cache"
        _git(self.repo, "worktree", "add", "-qb", "feat-cache", str(wt), "origin/main")
        nested = wt / "scripts/workflow/__pycache__"
        nested.mkdir(parents=True)
        (nested / "x.cpython-314.pyc").write_bytes(b"pyc")
        wt_sh = self.home / "scripts/worktree.sh"

        # 软链接 __pycache__ 必须被拒绝
        outside = self.base / "outside-cache"
        outside.mkdir()
        (wt / "tests").mkdir()
        (wt / "tests/__pycache__").symlink_to(outside)
        p_sym = subprocess.run(
            ["bash", str(wt_sh), "remove", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertNotEqual(p_sym.returncode, 0)
        self.assertTrue(wt.exists())
        (wt / "tests/__pycache__").unlink()
        (wt / "tests").rmdir()

        # 普通嵌套 __pycache__ 应自动豁免并成功移除工作树
        p_ok = subprocess.run(
            ["bash", str(wt_sh), "remove", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_ok.returncode, 0, (p_ok.stdout, p_ok.stderr))
        self.assertFalse(wt.exists())

    def test_worktree_remove_exempts_build_caches_and_preserves_secrets(self):
        wt = self.wt_base / "demo-repo/feat-build-cache"
        _git(self.repo, "worktree", "add", "-qb", "feat-build-cache", str(wt), "origin/main")
        (wt / ".gitignore").write_text(
            "dist/\n.vite/\n.ruff_cache/\n*.tsbuildinfo\n.env.local\n",
            encoding="utf-8",
        )
        _git(wt, "add", ".gitignore")
        _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "commit", "-qm", "add build gitignore")
        wt_sh = self.home / "scripts/worktree.sh"

        # 常见构建缓存目录与根级 *.tsbuildinfo 应豁免，但 .env.local 与软链接 dist 必须拦截
        (wt / "dist").mkdir()
        (wt / "dist/app.js").write_text("console.log(1)\n", encoding="utf-8")
        (wt / ".vite").mkdir()
        (wt / ".vite/deps.json").write_text("{}\n", encoding="utf-8")
        (wt / "packages/web/dist").mkdir(parents=True)
        (wt / "packages/web/dist/index.js").write_text("export {}\n", encoding="utf-8")
        (wt / "sub/.ruff_cache").mkdir(parents=True)
        (wt / "sub/.ruff_cache/state").write_text("ok", encoding="utf-8")
        (wt / "tsconfig.app.tsbuildinfo").write_text("{}", encoding="utf-8")

        # 1) .env.local 绝不能被静默删除
        (wt / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
        p_env = subprocess.run(
            ["bash", str(wt_sh), "remove", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertNotEqual(p_env.returncode, 0)
        self.assertTrue((wt / ".env.local").exists())
        (wt / ".env.local").unlink()

        # 2) 软链接 dist 必须拦截
        outside = self.base / "outside-dist"
        outside.mkdir()
        shutil.rmtree(wt / "dist")
        (wt / "dist").symlink_to(outside)
        p_sym = subprocess.run(
            ["bash", str(wt_sh), "remove", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertNotEqual(p_sym.returncode, 0)
        self.assertTrue(wt.exists())
        (wt / "dist").unlink()
        (wt / "dist").mkdir()
        (wt / "dist/app.js").write_text("ok", encoding="utf-8")

        # 3) 合法构建缓存全部自动豁免，worktree 正常删除
        p_ok = subprocess.run(
            ["bash", str(wt_sh), "remove", "app", str(wt)],
            cwd=self.home, capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_ok.returncode, 0, (p_ok.stdout, p_ok.stderr))
        self.assertFalse(wt.exists())

    def test_candidate_reset_cannot_bypass_blocked_review_or_wipe_rework_rounds(self):
        wt = self.wt_base / "demo-repo/feat-rework"
        _git(self.repo, "worktree", "add", "-qb", "feat-rework", str(wt), "origin/main")
        (wt / "app.txt").write_text("v1\n", encoding="utf-8")
        _git(wt, "add", "app.txt")
        _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "commit", "-qm", "v1")

        task = self._run_wf("task", "create", "--repo", "app", "--title", "测试熔断防绕过")["result"]
        tid = task["id"]
        ctx1 = self._run_wf("context", "--task", tid, "--tree", str(wt))["result"]
        b1 = ctx1["review_target"]["binding_id"]

        # 1. R1 审查打回后，--candidate 重置必须被拒绝（不能抹掉阻塞）
        adv1 = self._run_wf(
            "task", "advance", tid, "--rev", "1", "--tree", str(wt),
            "--review", "blocked", "--reviewer", "rev-1", "--review-of", b1,
        )["result"]
        self.assertEqual(adv1["rev"], 2)
        err = self._run_wf("task", "advance", tid, "--rev", "2", "--candidate", "manual-reset", code=2)["error"]
        self.assertEqual(err["code"], "INVALID_STATE")

        # 2. 新提交 R2 通过后，即使执行 --candidate 重置，历史 _blocked_review_bindings 仍保留，返工轮次不被清零
        (wt / "app.txt").write_text("v2\n", encoding="utf-8")
        _git(wt, "add", "app.txt")
        _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "commit", "-qm", "v2")
        ctx2 = self._run_wf("context", "--task", tid, "--tree", str(wt))["result"]
        b2 = ctx2["review_target"]["binding_id"]
        self.assertEqual(ctx2["review_target"]["rework_rounds"], 1)
        self._run_wf(
            "task", "advance", tid, "--rev", "2", "--tree", str(wt),
            "--review", "pass", "--reviewer", "rev-2", "--review-of", b2,
        )
        self._run_wf("task", "advance", tid, "--rev", "3", "--candidate", "manual-reset")
        ctx3 = self._run_wf("context", "--task", tid, "--tree", str(wt))["result"]
        self.assertEqual(ctx3["review_target"]["rework_rounds"], 1, "--candidate 重置不得清零历史返工轮次")

    def test_explicit_empty_stage_next_blocks_outgoing_transitions(self):
        from workflow import core, packs as wf_packs
        wf_path = self.home / "work/acme/config/workflow.json"
        wf_path.write_text(json.dumps({
            "schema": 1,
            "pack": "coding",
            "task_types": {
                "review": {
                    "stages": {
                        "open": {"label": "开放"},
                        "locked": {"label": "锁定终态", "next": [], "allow_complete": True},
                    },
                    "initial_stage": "open",
                }
            },
        }), encoding="utf-8")
        spec = wf_packs.resolve_workflow({"name": "acme", "pack": "coding"}, root=self.home).task_type("review")
        # 未声明 next 的阶段仍允许自由流转
        self.assertEqual(spec.validate_transition("open", "locked").name, "locked")
        # 显式声明 next: [] 的阶段允许原地保持，严格禁止转出到其他阶段
        self.assertEqual(spec.validate_transition("locked", "locked").name, "locked")
        with self.assertRaises(core.Error) as ctx:
            spec.validate_transition("locked", "open")
        self.assertEqual(ctx.exception.code, "INVALID_STATE")

    def test_doctor_failure_does_not_pollute_retro_telemetry(self):
        # 删掉 README.md 使 doctor --local 失败，确认不往 .local/retro/events.jsonl 写入故障事件
        (self.repo / "README.md").unlink()
        self._run_wf("doctor", "--local", code=4)
        events = self.home / ".local/retro/events.jsonl"
        self.assertFalse(events.exists(), "只读 doctor 失败不应写入遥测事件")

    def test_status_and_bootstrap_git_readonly_isolate_broken_global_gitconfig(self):
        # 模拟受限沙盒中不可读/损坏的全局 gitconfig（含无效 include 语法）
        bad_cfg = self.base / "broken.gitconfig"
        bad_cfg.write_text("[broken\n", encoding="utf-8")
        broken_env = dict(os.environ, WF_WORK="acme", GIT_CONFIG_GLOBAL=str(bad_cfg))

        # 1. ./scripts/status.sh 不受损坏全局 gitconfig 影响
        p_status = subprocess.run(
            ["bash", str(self.home / "scripts/status.sh")],
            cwd=self.home, capture_output=True, text=True, env=broken_env,
        )
        self.assertEqual(p_status.returncode, 0, (p_status.stdout, p_status.stderr))
        self.assertNotIn("ERROR", p_status.stdout)
        self.assertIn("demo-repo", p_status.stdout)

        # 2. ./wf init --repo-path 内部 _git_readonly 不受损坏全局 gitconfig 影响，能准确识别 Git 仓、defaultBranch 与 origin
        p_init = subprocess.run(
            [str(self.home / "wf"), "init", "probe", "--repo-path", f"app={self.repo}"],
            cwd=self.home, capture_output=True, text=True, env=broken_env,
        )
        self.assertEqual(p_init.returncode, 0, (p_init.stdout, p_init.stderr))
        probe_manifest = json.loads((self.home / "work/probe/config/repos.json").read_text(encoding="utf-8"))
        detected = probe_manifest["repos"][0]
        self.assertEqual(detected["defaultBranch"], "main")
        self.assertEqual(detected["remote"], str(self.remote))

    def test_merged_removed_worktree_allows_task_complete_but_unmerged_or_tampered_blocks(self):
        # FB-6801ff683024: 先合并推送并删掉 worktree 再 task complete：
        # 1) 未合入 origin/main 就删 worktree -> 仍严格阻断 (app:stale_gate)
        wt1 = self.wt_base / "demo-repo/feat-unmerged"
        _git(self.repo, "worktree", "add", "-qb", "feat-unmerged", str(wt1), "origin/main")
        (wt1 / "unmerged.txt").write_text("draft\n", encoding="utf-8")
        _git(wt1, "add", "unmerged.txt")
        _git(wt1, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "commit", "-qm", "unmerged")
        t1 = self._run_wf("task", "create", "--repo", "app", "--title", "未合并删工作树仍阻断")["result"]["id"]
        self._run_wf("gate", "run", "app", str(wt1), "--task", t1)
        b1 = self._run_wf("context", "--task", t1)["result"]["review_target"]["binding_id"]
        self._run_wf("task", "advance", t1, "--rev", "2", "--review", "pass", "--reviewer", "r1", "--review-of", b1)
        self.assertTrue(self._run_wf("task", "check", t1)["result"]["ready"])
        repos_cfg = self.home / "work/acme/config/repos.json"
        orig_repos = repos_cfg.read_text(encoding="utf-8")
        downgraded = json.loads(orig_repos)
        downgraded["repos"][0]["mode"] = "reference"
        repos_cfg.write_text(json.dumps(downgraded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertIn("app:stale_gate", self._run_wf("task", "check", t1, code=4)["result"]["gaps"])
        repos_cfg.write_text(orig_repos, encoding="utf-8")
        _git(self.repo, "worktree", "remove", str(wt1))
        chk_unmerged = self._run_wf("task", "check", t1, code=4)["result"]
        self.assertIn("app:stale_gate", chk_unmerged["gaps"])
        self._run_wf("task", "complete", t1, "--rev", "3", code=4)

        # 2) 已合入 origin/main 并清理 worktree -> 允许通过 task check 并顺滑 task complete
        wt2 = self.wt_base / "demo-repo/feat-merged"
        _git(self.repo, "worktree", "add", "-qb", "feat-merged", str(wt2), "origin/main")
        (wt2 / "merged.txt").write_text("shipped\n", encoding="utf-8")
        _git(wt2, "add", "merged.txt")
        _git(wt2, "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "commit", "-qm", "merged")
        t2 = self._run_wf("task", "create", "--repo", "app", "--title", "已合并删工作树可结案")["result"]["id"]
        self._run_wf("gate", "run", "app", str(wt2), "--task", t2)
        b2 = self._run_wf("context", "--task", t2)["result"]["review_target"]["binding_id"]
        self._run_wf("task", "advance", t2, "--rev", "2", "--review", "pass", "--reviewer", "r2", "--review-of", b2)
        _git(self.repo, "merge", "--ff-only", "feat-merged")
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "worktree", "remove", str(wt2))
        self.assertFalse(wt2.exists())
        self.assertTrue(self._run_wf("task", "check", t2)["result"]["ready"])

        # 3) 若 test.sh 被篡改（runner 摘要不匹配），即使已合并也必须阻断
        runner = self.home / "work/acme/env/demo-repo/local/test.sh"
        orig_runner = runner.read_text(encoding="utf-8")
        runner.write_text(orig_runner + "# tampered\n", encoding="utf-8")
        self.assertIn("app:stale_gate", self._run_wf("task", "check", t2, code=4)["result"]["gaps"])
        runner.write_text(orig_runner, encoding="utf-8")

        # 4) 若收据 state.tree 与 gate_key 不一致，或仓库降级为 reference，必须阻断
        receipt_dir = self.home / ".local/test-gates/acme"
        receipt_files = list(receipt_dir.glob("*.json"))
        self.assertTrue(receipt_files)
        for rf in receipt_files:
            data = json.loads(rf.read_text(encoding="utf-8"))
            if data.get("task") == t2:
                orig_text = rf.read_text(encoding="utf-8")
                data["state"]["tree"] = str(wt2) + "-tampered"
                rf.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertIn("app:stale_gate", self._run_wf("task", "check", t2, code=4)["result"]["gaps"])
                rf.write_text(orig_text, encoding="utf-8")
                break
        repos_cfg.write_text(json.dumps(downgraded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertIn("app:stale_gate", self._run_wf("task", "check", t2, code=4)["result"]["gaps"])
        repos_cfg.write_text(orig_repos, encoding="utf-8")

        done = self._run_wf("task", "complete", t2, "--rev", "3")["result"]
        self.assertEqual(done["status"], "done")

    def test_test_runner_isolates_duplicate_filenames_and_reports_import_errors(self):
        """回归：test_runner 跨目录同名测试文件互不碰撞，且导入失败直接暴露真实异常。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir(parents=True)
            (root / "work/w1/tests").mkdir(parents=True)
            (root / "tests/test_dup.py").write_text(
                "import unittest\n"
                "class FrameworkDupTest(unittest.TestCase):\n"
                "    def test_fw(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            (root / "work/w1/tests/test_dup.py").write_text(
                "import unittest\n"
                "class WorkDupTest(unittest.TestCase):\n"
                "    def test_work(self):\n"
                "        self.assertEqual(2 + 2, 4)\n",
                encoding="utf-8",
            )
            runner = Path(__file__).resolve().parents[1] / "scripts/test_runner.py"
            env = dict(os.environ, WF_ACTIVE_WORKS="w1", WF_TEST_JOBS="2")
            ok = subprocess.run([sys.executable, "-B", str(runner)], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("Ran 2 tests across 2 files", ok.stdout)

            (root / "work/w1/tests/test_broken.py").write_text(
                "import nonexistent_module_for_runner_check_xyz\n",
                encoding="utf-8",
            )
            bad = subprocess.run([sys.executable, "-B", str(runner)], cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("ModuleNotFoundError", bad.stderr)
            self.assertNotIn("_FailedTest", bad.stderr)


if __name__ == "__main__":
    unittest.main()
