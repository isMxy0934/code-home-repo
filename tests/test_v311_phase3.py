"""V3.1.1 Phase 3 回归测试：多 Work 故障隔离、归档目录防误选、防接管历史记录与多 Work 自检。"""
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
from test_workflow_cli import CLI  # noqa: E402


class MultiWorkIsolationPhase3Tests(CLI):
    def _write_work(self, name, repo_path, alias="api", repo_name="demo-api", status="active"):
        cfg = self.root / "work" / name / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "repos.json").write_text(json.dumps({
            "baseDir": str(repo_path.parent),
            "worktreeBaseDir": str(self.root / f"wt-{name}"),
            "branchPolicy": {"style": "kebab-case"},
            "repos": [{
                "alias": alias, "name": repo_name, "mode": "active",
                "path": str(repo_path), "remote": f"https://example.org/{repo_name}.git",
                "defaultBranch": "main", "stack": "Python", "contextFiles": ["README.md"],
            }],
        }), encoding="utf-8")
        (cfg / "work.json").write_text(json.dumps({
            "name": name, "schema": 1, "rev": 1, "status": status, "repos": [alias],
        }), encoding="utf-8")

    def test_broken_work_is_isolated_from_healthy_work(self):
        """一个 Work 的 work.json 或 repos.json 损坏，绝不能拖垮其他健康 Work。"""
        bad1 = self.root / "work/broken-repos/config"
        bad1.mkdir(parents=True)
        (bad1 / "work.json").write_text(json.dumps({
            "name": "broken-repos", "schema": 1, "rev": 1, "status": "active", "repos": ["api"],
        }), encoding="utf-8")
        (bad1 / "repos.json").write_text("{not valid json", encoding="utf-8")

        bad2 = self.root / "work/legacy-missing/config"
        bad2.mkdir(parents=True)
        (bad2 / "work.json").write_text(json.dumps({
            "name": "legacy-missing", "schema": 1, "rev": 1, "status": "active", "repos": ["backend"],
        }), encoding="utf-8")

        # demo 必须照常工作
        shown = self.call("work", "show", "--work", "demo")
        self.assertEqual(shown["name"], "demo")
        listed = self.invoke("work", "list")
        self.assertEqual([w["name"] for w in listed["result"]], ["demo"])
        warnings_text = "\n".join(listed["warnings"])
        self.assertIn("broken-repos", warnings_text)
        self.assertIn("legacy-missing", warnings_text)

        # 显式访问损坏 Work 返回明确错误（缺失 repos.json 给出迁移提示）
        err1 = self.invoke("work", "show", "--work", "broken-repos", code=2, error="INVALID_DATA")
        self.assertIn("broken-repos", err1["error"]["message"])
        err2 = self.invoke("work", "show", "--work", "legacy-missing", code=2, error="INVALID_DATA")
        self.assertIn("work/legacy-missing/config/repos.json", err2["error"]["message"])

    def test_invalid_paths_and_null_env_are_isolated(self):
        import project
        for name, field in (("relative", "path"), ("bad-base", "worktreeBaseDir"), ("bad-env", "env")):
            self._write_work(name, self.root / name)
            cfg = self.root / "work" / name / "config"
            path = cfg / ("work.json" if field == "env" else "repos.json")
            data = json.loads(path.read_text())
            if field == "path":
                data["repos"][0][field] = "."
            else:
                data[field] = None if field == "env" else "."
            path.write_text(json.dumps(data))
            self.invoke("work", "show", "--work", name, code=2, error="INVALID_DATA")
            self.assertEqual(self.call("work", "resolve")["name"], "demo")
        self.assertEqual(project.discover_works(self.root), ["demo"])
        self.call("env", "start", "backend", "--work", "demo", "--dry-run")

    def test_invalid_catalog_entry_cannot_be_published(self):
        self._write_work("pending", self.root / "src-pending")
        cfg = self.root / "work/pending/config"
        work = cfg / "work.json"
        before = work.read_bytes()
        work.unlink()
        manifest = cfg / "repos.json"
        data = json.loads(manifest.read_text())
        data["repos"].append(dict(alias="bad", name="bad", mode="active"))
        manifest.write_text(json.dumps(data))
        self.invoke("work", "create", "pending", "--repo", "bad", code=2, error="INVALID_DATA")
        self.assertFalse(work.exists())
        work.write_bytes(before)
        self.invoke("repo", "register", "bad", "--rev", 1, "--work", "pending", code=2, error="INVALID_DATA")
        self.assertEqual(work.read_bytes(), before)

    def _assert_implicit_write_blocked(self, *directories):
        for cwd in directories:
            cwd.mkdir(parents=True, exist_ok=True)
            with self.subTest(cwd=cwd):
                p = subprocess.run([self.root / "wf", "idea", "create", "--title", "误写测试"],
                                   cwd=cwd, capture_output=True, text=True, env=self.env)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertEqual(json.loads(p.stdout)["error"]["code"], "INVALID_DATA")

    def test_hidden_symlink_and_invalid_worktree_name_block_implicit_routing(self):
        work = self.root / "work"
        for name in ("broken-link", "pending-link"):
            target = self.root / name
            (target / "config").mkdir(parents=True)
            if name == "broken-link":
                (target / "config/work.json").write_text("{broken")
            (work / name).symlink_to(target, target_is_directory=True)
        self._write_work("invalid-name", self.root / "src-invalid", repo_name=".github")
        self._assert_implicit_write_blocked(
            work / "broken-link/config", work / "pending-link/config", work / ".hidden/tasks",
            self.root / "wt-invalid-name/.github/topic",
        )
        self.assertEqual(self.call("work", "resolve")["name"], "demo")

    def test_missing_work_config_blocks_implicit_routing(self):
        repo = self.root / "src-missing"
        self._write_work("missing", repo)
        folder = self.root / "work/missing"
        (folder / "config/work.json").unlink()
        self._assert_implicit_write_blocked(folder / "config", repo, self.root / "wt-missing/demo-api/topic")
        self.assertEqual(self.call("work", "resolve")["name"], "demo")
        self.call("work", "create", "missing", "--repo", "api")

    def test_archived_work_cwd_does_not_fall_back_to_other_active_work(self):
        """在已归档项目的业务仓目录下运行 ./wf，绝不能静默落到另一个活跃 Work。"""
        arch_repo = self.root / "src-old/old-app"
        arch_repo.mkdir(parents=True)
        self._write_work("oldproj", arch_repo, alias="app", repo_name="old-app", status="archived")

        # 在已归档目录运行只读 resolve 应识别到 oldproj（而不是 demo）
        p_read = subprocess.run([self.root / "wf", "work", "resolve"], cwd=arch_repo,
                                capture_output=True, text=True, env=self.env)
        self.assertEqual(p_read.returncode, 0, p_read.stdout + p_read.stderr)
        self.assertEqual(json.loads(p_read.stdout)["result"]["name"], "oldproj")

        # 在已归档目录尝试写入必须拒绝 READ_ONLY，绝不静默写入 demo
        p_write = subprocess.run([self.root / "wf", "idea", "create", "--title", "误写测试"],
                                 cwd=arch_repo, capture_output=True, text=True, env=self.env)
        self.assertEqual(p_write.returncode, 2, p_write.stdout + p_write.stderr)
        obj = json.loads(p_write.stdout)
        self.assertEqual(obj["error"]["code"], "READ_ONLY")
        self.assertEqual(obj["work"], "oldproj")

    def test_work_create_refuses_directory_with_existing_managed_records(self):
        """目标目录已存在历史受管记录（如 tasks/*.md）时，work create 必须拒绝接管。"""
        orphan = self.root / "work/orphan"
        (orphan / "tasks").mkdir(parents=True)
        (orphan / "tasks/TASK-0123456789ab.md").write_text("---\n{}\n---\nold\n", encoding="utf-8")
        self.invoke("work", "create", "orphan", code=3, error="CONFLICT")

    def test_project_discover_works_handles_multiple_active_and_ignores_archived_broken(self):
        """project.discover_works 统一发现全部活跃健康 Work，支持多 Work 逐个检查。"""
        import project
        repo2 = self.root / "src-x/x-api"
        repo2.mkdir(parents=True)
        self._write_work("zeta", repo2, alias="backend", repo_name="x-api", status="active")
        repo3 = self.root / "src-z/z-api"
        repo3.mkdir(parents=True)
        self._write_work("oldz", repo3, alias="backend", repo_name="z-api", status="archived")
        bad = self.root / "work/badw/config"
        bad.mkdir(parents=True)
        (bad / "work.json").write_text("{corrupt", encoding="utf-8")

        self.assertEqual(project.discover_works(self.root), ["demo", "zeta"])
        with self.assertRaises(ValueError):
            project.work_name(self.root)

    def test_broken_utf8_and_malformed_schema_isolated(self):
        """非 UTF-8 字节与结构异常的 repos.json/work.json 均被隔离，不拖垮健康 Work。"""
        import project
        bad_utf8 = self.root / "work/bad-utf8/config"
        bad_utf8.mkdir(parents=True)
        (bad_utf8 / "work.json").write_bytes(b"\xff\xfe\x00invalid")

        bad_schema = self.root / "work/bad-schema/config"
        bad_schema.mkdir(parents=True)
        (bad_schema / "work.json").write_text(json.dumps({
            "name": "bad-schema", "schema": 1, "rev": 1, "status": "active",
            "repos": ["api"], "env": "not-a-dict",
        }), encoding="utf-8")
        (bad_schema / "repos.json").write_text(json.dumps({
            "repos": [{"alias": "api", "name": "x", "mode": "active"}],  # 缺 path
        }), encoding="utf-8")

        self.assertEqual(project.discover_works(self.root), ["demo"])
        listed = self.invoke("work", "list")
        self.assertEqual([w["name"] for w in listed["result"]], ["demo"])
        warnings_text = "\n".join(listed["warnings"])
        self.assertIn("bad-utf8", warnings_text)
        self.assertIn("bad-schema", warnings_text)

    def test_archived_cwd_blocks_even_with_repo_flag_and_broken_cwd_fails_closed(self):
        """归档 Work 目录下即使传入同名 --repo 也绝不落到其他活跃 Work；损坏 Work 目录下同样拒绝静默回退。"""
        arch_repo = self.root / "src-old/old-backend"
        arch_repo.mkdir(parents=True)
        self._write_work("oldproj", arch_repo, alias="backend", repo_name="old-backend", status="archived")

        # 即使显式传 --repo backend（demo 也有 backend），仍应锁定 oldproj 并拒绝写入
        p_repo = subprocess.run(
            [self.root / "wf", "task", "create", "--title", "误跨项目", "--repo", "backend"],
            cwd=arch_repo, capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_repo.returncode, 2, p_repo.stdout + p_repo.stderr)
        obj = json.loads(p_repo.stdout)
        self.assertEqual(obj["error"]["code"], "READ_ONLY")
        self.assertEqual(obj["work"], "oldproj")

        # 在 work/<archived> 子目录下同样锁定归档 Work
        p_wdir = subprocess.run(
            [self.root / "wf", "work", "resolve"],
            cwd=self.root / "work/oldproj", capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_wdir.returncode, 0, p_wdir.stdout + p_wdir.stderr)
        self.assertEqual(json.loads(p_wdir.stdout)["result"]["name"], "oldproj")

        # 在损坏 Work 目录下绝不能静默回退到 demo
        bad_dir = self.root / "work/broken-cwd"
        (bad_dir / "config").mkdir(parents=True)
        (bad_dir / "config/work.json").write_text("{corrupt", encoding="utf-8")
        p_bad = subprocess.run(
            [self.root / "wf", "work", "resolve"],
            cwd=bad_dir, capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
        self.assertEqual(json.loads(p_bad.stdout)["error"]["code"], "INVALID_DATA")

    def test_work_create_checks_nested_records_and_preplaced_repos_json(self):
        """work create 递归检查历史受管目录，并对预置 repos.json 无条件校验。"""
        nested = self.root / "work/nested-old/tasks/sub"
        nested.mkdir(parents=True)
        (nested / "old.md").write_text("legacy", encoding="utf-8")
        self.invoke("work", "create", "nested-old", code=3, error="CONFLICT")

        bad_pre = self.root / "work/bad-pre/config"
        bad_pre.mkdir(parents=True)
        (bad_pre / "repos.json").write_text("{broken", encoding="utf-8")
        self.invoke("work", "create", "bad-pre", code=2, error="INVALID_DATA")
        self.assertFalse((bad_pre / "work.json").exists())

        good_pre = self.root / "work/good-pre/config"
        good_pre.mkdir(parents=True)
        (good_pre / "repos.json").write_text(json.dumps({
            "baseDir": str(self.root / "src-g"),
            "worktreeBaseDir": str(self.root / "wt-g"),
            "branchPolicy": {"style": "kebab-case"},
            "repos": [{
                "alias": "api", "name": "g-api", "mode": "active",
                "path": str(self.root / "src-g/g-api"),
                "remote": "https://example.org/g-api.git",
                "defaultBranch": "main", "stack": "Go", "contextFiles": ["README.md"],
            }],
        }), encoding="utf-8")
        created = self.call("work", "create", "good-pre")
        self.assertEqual(created["name"], "good-pre")
        self.assertEqual(created["repos"], [])

    def test_check_sh_fails_when_any_work_is_broken(self):
        """scripts/check.sh 必须在存在损坏 Work 时非零退出，不能静默跳过。"""
        bad = self.root / "work/broken-check/config"
        bad.mkdir(parents=True)
        (bad / "work.json").write_text("{broken", encoding="utf-8")
        script = self.scripts / "check.sh"
        script.write_bytes((ROOT / "scripts/check.sh").read_bytes())
        (self.scripts / "test_runner.py").write_bytes((ROOT / "scripts/test_runner.py").read_bytes())
        p = subprocess.run(["bash", script], cwd=self.root, capture_output=True, text=True, env=self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Work broken-check 配置异常", p.stderr)

    def test_discover_works_excludes_missing_repos_and_malformed_work_meta(self):
        """project.discover_works 必须与 Workspace 保持一致，过滤缺 repos.json 或字段异常的 Work。"""
        import project
        for name, meta in (
            ("missing-manifest", {"name": "missing-manifest", "schema": 1, "rev": 1, "status": "active", "repos": ["api"]}),
            ("bad-rev", {"name": "bad-rev", "schema": 1, "rev": "1", "status": "active", "repos": []}),
            ("dup-repos", {"name": "dup-repos", "schema": 1, "rev": 1, "status": "active", "repos": ["api", "api"]}),
            ("obj-repos", {"name": "obj-repos", "schema": 1, "rev": 1, "status": "active", "repos": [{"bad": 1}]}),
        ):
            cfg = self.root / "work" / name / "config"
            cfg.mkdir(parents=True)
            (cfg / "work.json").write_text(json.dumps(meta), encoding="utf-8")
        self.assertEqual(project.discover_works(self.root), ["demo"])
        self.assertEqual(project.work_name(self.root), "demo")

    def test_ancestor_symlink_under_work_does_not_break_healthy_root(self):
        """work/ 下指向祖先目录的误建软链接不得拖垮 Home Repo 根目录的正常调用。"""
        (self.root / "work/up-link").symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.call("work", "resolve")["name"], "demo")

    def test_env_show_auto_routes_by_repo_in_multi_work(self):
        """多活跃 Work 下，wf env show <repo> 应按仓库归属自动选中目标 Work，guide 仍需明确 --work。"""
        other_repo = self.root / "src-other/other-api"
        other_repo.mkdir(parents=True)
        self._write_work("other", other_repo, alias="otherapi", repo_name="other-api", status="active")
        vdir = self.root / "work/demo/env/demo-backend-core/verification"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "README.md").write_text("# Index\n", encoding="utf-8")
        shown = self.invoke("env", "show", "backend", "--topic", "index")
        self.assertEqual(shown["work"], "demo")
        self.invoke("env", "show", "guide", code=2, error="AMBIGUOUS")

    def test_check_sh_runs_without_active_works_and_discovers_work_tests(self):
        """无活跃 Work 时 check.sh 应仅运行框架单测；存在活跃 Work 时同时发现其私有 tests/。"""
        import shutil
        shutil.rmtree(self.root / "work")
        script = self.scripts / "check.sh"
        script.write_bytes((ROOT / "scripts/check.sh").read_bytes())
        (self.scripts / "test_runner.py").write_bytes((ROOT / "scripts/test_runner.py").read_bytes())
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/test_fw.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        p = subprocess.run(["bash", script], cwd=self.root, capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Ran 1 tests across 1 files", p.stdout)
        self.assertIn("OK", p.stdout)

        # 挂载活跃 Work 及其私有测试后，应同时跑通框架单测 + 私有测试
        repo_dir = self.root / "src-priv/priv-api"
        repo_dir.mkdir(parents=True)
        self._write_work("priv", repo_dir, alias="api", repo_name="priv-api", status="active")
        repos_cfg = self.root / "work/priv/config/repos.json"
        cfg_data = json.loads(repos_cfg.read_text(encoding="utf-8"))
        cfg_data["repos"][0]["mode"] = "reference"
        repos_cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
        (self.root / "work/priv/tests").mkdir(parents=True)
        (self.root / "work/priv/tests/test_priv.py").write_text(
            "import unittest\nclass P(unittest.TestCase):\n    def test_priv(self): self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )
        shutil.copy2(ROOT / "scripts/doctor.py", self.scripts)
        shutil.copy2(ROOT / "scripts/project.py", self.scripts)
        shutil.copy2(ROOT / "scripts/vendor_skills.py", self.scripts)
        (self.scripts / "workflow.json").unlink(missing_ok=True)
        from test_safeguards import strip_pack_skills
        strip_pack_skills(self.root)
        (self.root / "AGENTS.md").write_text("# Home\n", encoding="utf-8")
        (self.root / "README.md").write_text("# Home\n", encoding="utf-8")
        (self.root / ".agents/rules").mkdir(parents=True)
        (self.root / ".agents/rules/core-workflow.md").write_text("# Rules\n", encoding="utf-8")
        (self.root / ".agents/skills/wf-demo").mkdir(parents=True)
        (self.root / ".agents/skills/wf-demo/SKILL.md").write_text(
            "---\nname: wf-demo\ndescription: Demo\n---\n", encoding="utf-8",
        )
        p2 = subprocess.run(["bash", script], cwd=self.root, capture_output=True, text=True, env=self.env)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertIn("Ran 2 tests across 2 files (framework=1, work=1)", p2.stdout)
