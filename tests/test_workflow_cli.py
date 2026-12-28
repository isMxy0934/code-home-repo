"""通过真实 CLI 进程验证公开契约。不依赖业务仓、网络或已存在的索引。"""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from _fast_cli import clone_git_fixture, run_wf

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = dict(total=1000, errors=5, snapshot="sample-v1", coverage=True)
RULE = dict(metric="scope_timeout", min_samples=100, max_rate=0.02, snapshot="sample-v1")


class CLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "独立 home"
        self.scripts = self.root / "scripts"
        self.scripts.mkdir(parents=True)
        shutil.copytree(ROOT / "scripts/workflow", self.scripts / "workflow")
        shutil.copytree(ROOT / "packs/coding", self.root / "packs/coding", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(ROOT / "scripts/workflow.json", self.scripts)
        shutil.copy2(ROOT / "wf", self.root)
        self.home = self.root / "work/demo"
        self._init_demo_config()
        self.index = self.root / "tmp/cache/sqlite/demo/index.db"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        self.env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def _init_demo_config(self):
        cfg = self.home / "config"
        (cfg / "replays").mkdir(parents=True, exist_ok=True)
        src = self.root / "src"
        (cfg / "repos.json").write_text(json.dumps({
            "baseDir": str(src),
            "worktreeBaseDir": str(self.root / "trees"),
            "branchPolicy": {"style": "kebab-case", "disallowedPrefixes": [], "quickDeployPrefix": "dev/"},
            "repos": [
                {
                    "alias": "backend", "name": "demo-backend-core", "mode": "active",
                    "path": str(src / "demo-backend-core"),
                    "remote": "https://github.com/example/demo-backend-core.git",
                    "defaultBranch": "main", "stack": "Java", "contextFiles": ["README.md"],
                    "testPhases": ["unit", "it"],
                },
                {
                    "alias": "admin", "name": "demo-admin-web", "mode": "active",
                    "path": str(src / "demo-admin-web"),
                    "remote": "https://github.com/example/demo-admin-web.git",
                    "defaultBranch": "main", "stack": "TypeScript", "contextFiles": ["README.md"],
                    "testPhases": ["node"],
                },
                {
                    "alias": "web", "name": "demo-client-web", "mode": "reference",
                    "path": str(src / "demo-client-web"),
                    "remote": "https://github.com/example/demo-client-web.git",
                    "defaultBranch": "main", "stack": "TypeScript", "contextFiles": [],
                },
                {
                    "alias": "mobile", "name": "demo-client-mobile", "mode": "reference",
                    "path": str(src / "demo-client-mobile"),
                    "remote": "https://github.com/example/demo-client-mobile.git",
                    "defaultBranch": "main", "stack": "TypeScript", "contextFiles": [],
                },
            ],
        }), encoding="utf-8")
        (cfg / "work.json").write_text(json.dumps({
            "schema": 1, "name": "demo", "rev": 1,
            "repos": ["backend", "admin", "web", "mobile"],
            "status": "active",
            "risk_paths": {
                "backend": {
                    "critical_business": ["src/main/**/payment/*", "src/main/**/order/*", "src/main/**/orders/*"],
                    "performance": ["src/main/**/search/**/cache/*"],
                    "reliability": ["src/main/**/search/sync/*"],
                },
                "admin": {
                    "critical_business": ["features/payments/*", "features/orders/*"],
                    "auth": ["features/auth/*"],
                },
            },
            "env": {
                "backend": {"treeArg": "--core", "url": "http://localhost:18081"},
                "admin": {"treeArg": "--admin", "url": "http://localhost:3050/local-login"},
                "cross-repo": {"members": ["backend", "admin"]},
            },
        }), encoding="utf-8")
        (cfg / "rules.md").write_text(
            "# Demo Project Rules\n\n- `demo-backend-core`: keep API contracts backward compatible.\n"
            "- `demo-admin-web`: keep feature modules isolated.\n",
            encoding="utf-8",
        )
        (cfg / "replays/synthetic-scope.json").write_text(json.dumps({
            "config": "synthetic-v1",
            "versions": {
                "base": {"scope_timeout": {"total": 1000, "errors": 30, "snapshot": "sample-v1", "coverage": True}},
                "first": {"scope_timeout": {"total": 1000, "errors": 20, "snapshot": "sample-v1", "coverage": True}},
                "second": {"scope_timeout": {"total": 1000, "errors": 5, "snapshot": "sample-v1", "coverage": True}},
                "short": {"scope_timeout": {"total": 3, "errors": 0, "snapshot": "sample-v1", "coverage": True}},
            },
        }), encoding="utf-8")

    def raw(self, *args, payload=None, env=None, force_subprocess=False):
        return run_wf(
            self.root, args, payload=payload, cwd=self.root,
            env=dict(self.env, **(env or {})), timeout=15, force_subprocess=force_subprocess,
        )

    def invoke(self, *args, data=None, code=0, error=None, env=None):
        payload = None
        if data is not None:
            args += ("--input", "-")
            payload = json.dumps(data)
        p = self.raw(*args, payload=payload, env=env)
        self.assertEqual(p.returncode, code, (args, p.stdout[:1500], p.stderr))
        self.assertEqual(p.stderr, "")
        obj = json.loads(p.stdout)
        self.assertEqual(set(obj), {"api_version", "work", "dry_run", "result", "ok", "error", "warnings"})
        self.assertEqual(obj["api_version"], 1)
        self.assertEqual(obj["ok"], code == 0)
        if code:
            self.assertEqual(obj["error"]["code"], error or "INCOMPLETE")
        return obj

    def call(self, *args, **kwargs):
        return self.invoke(*args, **kwargs)["result"]

    def enable_human_signoff(self, *, light_rounds=None, standard_rounds=None):
        wf_path = self.home / "config/workflow.json"
        data = json.loads(wf_path.read_text(encoding="utf-8")) if wf_path.is_file() else {"schema": 1}
        deliv = data.setdefault("task_types", {}).setdefault("delivery", {})
        deliv["complete_guards"] = ["no_blocker", "git_gate", "code_review", "human_signoff"]
        if light_rounds is not None or standard_rounds is not None:
            rounds = deliv.setdefault("guard_config", {}).setdefault("code_review", {}).setdefault("rounds", {})
            if light_rounds is not None:
                rounds["light"] = light_rounds
            if standard_rounds is not None:
                rounds["standard"] = standard_rounds
        wf_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def task(self, *extra, title="超时优化", kind="delivery"):
        return self.call("task", "create", "--repo", "backend", "--title", title,
                         "--type", kind, "--acceptance", "超时率低于 2%", *extra)

    def gate_fixture(self, alias="backend", branch="demo"):
        """注册真实本地 Git 工作树；测试程序只上报合成计数。"""
        for name in ("gate.py", "project.py", "worktree.sh"):
            shutil.copy2(ROOT / "scripts" / name, self.scripts)
        catalog = self.home / "config/repos.json"
        config = json.loads(catalog.read_text())
        entry = next(r for r in config["repos"] if r["alias"] == alias)
        tree = self.root / ("repo " + alias)
        remote = self.root / (alias + ".git")
        clone_git_fixture(tree, remote, branch=branch)
        entry.update(path=str(tree), remote=str(remote), testPhases=["unit"], defaultBranch="main")
        config["worktreeBaseDir"] = str(self.root / "trees")
        catalog.write_text(json.dumps(config))
        runner = self.home / "env" / entry["name"] / "local/test.sh"
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text("""#!/bin/sh
echo '{"unit":3}' > "$HOME_TEST_RESULTS"
""")
        runner.chmod(0o755)
        return tree

    def git(self, tree, *args):
        return subprocess.check_output(
            ["git", "-C", str(tree), "-c", "user.name=Test",
             "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false", *args],
            text=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
        ).strip()

    def review_binding_id(self, tid, *trees):
        args = ["context", "--task", tid]
        for t in trees:
            args.extend(["--tree", str(t)])
        return self.call(*args)["review_target"]["binding_id"]

    def review_flags(self, tid, *trees, reviewer="host:reviewer-a", verdict="pass"):
        return ("--review", verdict, "--reviewer", reviewer, "--review-of", self.review_binding_id(tid, *trees))

    def gated_task(self, *refs):
        tree = self.gate_fixture()
        args = [arg for ref in refs for arg in ("--link", ref)]
        task = self.task(*args, "--branch", "demo")
        self.call("gate", "run", "backend", tree, *self.review_flags(task["id"], tree))
        return task["id"]

    def case(self, **changes):
        c = self.call("case", "create", "--repo", "backend", "--tag", "scope", "--title", "作用域超时",
                      data={"body": "逐个统计两个 Provider", "rules": dict(RULE, **changes)})
        self.call("case", "publish", c["id"], "--rev", 1)
        return c["id"] + "@1"


class Contract(CLI):
    def test_missing_and_invalid_flags_are_machine_readable(self):
        for args in ([], ["task", "erase"], ["task", "create", "--path", "../a"],
                     ["work", "create", "../bad"], ["work", "create", "tmp"], ["issue", "list", "--limit", "101"],
                     ["task", "list", "--offset", str(2**63)],
                     ["work", "list", "--work", "a", "--work", "b"]):
            self.call(*args, code=2, error="INVALID_INPUT")
        for group in ("repo", "task", "issue", "case", "plan", "verify", "work"):
            self.assertIn("usage:", self.raw(group, "--help").stdout)

    def test_globals_order_and_default_scope(self):
        self.assertEqual(self.call("--json", "--work", "demo", "repo", "resolve", "backend"),
                         self.call("repo", "resolve", "demo-backend-core", "--work", "demo", "--json"))
        self.assertEqual(self.call("repo", "resolve", "web")["mode"], "reference")
        self.assertEqual(self.call("doctor")["isolation"], "local-unenforced")

    def test_wf_cli_subprocess_entrypoint(self):
        p_ok = self.raw("--work", "demo", "repo", "resolve", "backend", force_subprocess=True)
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertEqual(json.loads(p_ok.stdout)["result"]["name"], "demo-backend-core")
        p_err = self.raw("task", "erase", force_subprocess=True)
        self.assertEqual(p_err.returncode, 2)
        self.assertEqual(json.loads(p_err.stdout)["error"]["code"], "INVALID_INPUT")

    def test_preview_has_no_data_or_cache_effect(self):
        obj = self.invoke("issue", "record", "--repo", "backend", "--title", "预览", "--dry-run")
        self.assertTrue(obj["dry_run"])
        self.assertFalse(self.index.exists())
        self.assertFalse((self.home / "issues").exists())
        self.call("work", "create", "lab", "--dry-run")
        self.assertFalse((self.home.parent / "lab").exists())

    def test_bad_stdin_does_not_echo_content(self):
        for raw in ('{"body":"DO_NOT_ECHO"', '{"body":"DO_NOT_ECHO","path": "/tmp/external"}',
                    '["DO_NOT_ECHO"]', 'DO_NOT_ECHO' * 16000):
            p = self.raw("idea", "create", "--title", "hello", "--input", "-", payload=raw)
            self.assertEqual(p.returncode, 2)
            self.assertNotIn("DO_NOT_ECHO", p.stdout + p.stderr)
            self.assertIsNotNone(json.loads(p.stdout)["error"])

    def test_work_resolution_shared_repository_and_archive(self):
        t = self.task()
        lab_cfg = self.root / "work/lab/config"
        lab_cfg.mkdir(parents=True)
        shutil.copy2(self.home / "config/repos.json", lab_cfg / "repos.json")
        self.call("work", "create", "lab", "--repo", "backend")
        self.call("work", "resolve", code=2, error="AMBIGUOUS")
        self.call("repo", "resolve", "backend", code=2, error="AMBIGUOUS")
        self.assertEqual(self.call("repo", "resolve", "admin")["alias"], "admin")
        self.assertEqual(self.call("work", "resolve", env={"WF_WORK": "lab"})["name"], "lab")
        self.assertEqual(self.call("task", "context", t["id"], env={"WF_WORK": "lab"})["task"]["id"], t["id"])
        self.call("task", "show", t["id"], "--work", "lab", code=2, error="NOT_FOUND")
        self.call("repo", "resolve", "admin", "--work", "lab", code=2, error="REPO_NOT_FOUND")
        self.call("repo", "register", "admin", "--rev", 1, "--work", "lab")
        self.call("work", "archive", "lab", "--rev", 2)
        self.call("idea", "create", "--title", "物料", "--work", "lab", code=2, error="READ_ONLY")
        self.assertEqual(self.call("work", "resolve")["name"], "demo")
        self.call("work", "restore", "lab", "--rev", 3)
        self.assertEqual(self.call("dashboard", "--work", "lab")["task"]["count"], 0)

    def test_independent_work_repos_and_scoped_rules(self):
        # 两个 Work 各自维护 work/<Work>/config/repos.json，可以使用相同别名但指向不同仓库和分支策略
        other_cfg = self.root / "work/other/config"
        other_cfg.mkdir(parents=True)
        (other_cfg / "repos.json").write_text(json.dumps({
            "baseDir": str(self.root / "other-src"),
            "worktreeBaseDir": str(self.root / "other-wt"),
            "branchPolicy": {"style": "kebab-case", "disallowedPrefixes": [], "quickDeployPrefix": "preview/"},
            "repos": [{
                "alias": "backend",
                "name": "other-api",
                "mode": "active",
                "path": str(self.root / "other-src/other-api"),
                "remote": "https://github.com/example/other-api.git",
                "defaultBranch": "main",
                "stack": "Go",
                "contextFiles": ["README.md"],
            }],
        }), encoding="utf-8")
        self.call("work", "create", "other", "--repo", "backend")
        self.assertEqual(self.call("repo", "resolve", "backend", "--work", "demo")["name"], "demo-backend-core")
        self.assertEqual(self.call("repo", "resolve", "backend", "--work", "other")["name"], "other-api")
        self.assertEqual(self.call("repo", "resolve", "backend", "--work", "other")["branchPolicy"]["quickDeployPrefix"], "preview/")
        # 项目专属规则下沉到 work/<Work>/config/rules.md，work show / task context 一次返回目录与规则（不塞验证剧本）
        m_rules = self.call("work", "rules", "--work", "demo")
        self.assertTrue(m_rules["exists"])
        self.assertEqual(m_rules["path"], "work/demo/config/rules.md")
        self.assertIn("demo-admin-web", m_rules["body"])
        m_show = self.call("work", "show", "--work", "demo")
        expected_repos = json.loads((self.home / "config/work.json").read_text(encoding="utf-8"))["repos"]
        self.assertEqual([r["alias"] for r in m_show["repo_details"]], expected_repos)
        self.assertTrue({"backend", "admin"}.issubset(expected_repos))
        self.assertTrue(m_show["worktreeBaseDir"])
        self.assertNotIn("work_rules", m_show)
        self.assertNotIn("skills", m_show)
        m_show_full = self.call("work", "show", "--work", "demo", "--with-context")
        self.assertEqual(m_show_full["work_rules"]["path"], "work/demo/config/rules.md")
        self.assertNotIn("verification_topics", m_show_full)
        o_rules = self.call("work", "rules", "--work", "other")
        self.assertFalse(o_rules["exists"])
        self.assertEqual(o_rules["body"], "")
        o_show = self.call("work", "show", "--work", "other", "--with-context")
        self.assertEqual([r["name"] for r in o_show["repo_details"]], ["other-api"])
        self.assertNotIn("work_rules", o_show)
        t = self.task("--work", "demo")
        ctx = self.call("task", "context", t["id"])
        self.assertIn("work_rules", ctx)
        self.assertEqual(ctx["work_rules"]["path"], "work/demo/config/rules.md")
        # task context 只附带该任务实际关联的仓库详情，不塞无关仓库
        self.assertEqual([r["alias"] for r in ctx["repo_details"]], ["backend"])
        self.assertEqual(ctx["repo_details"][0]["name"], "demo-backend-core")
        self.assertTrue(ctx["worktreeBaseDir"])
        t2 = self.call("task", "create", "--work", "other", "--repo", "backend", "--title", "新项目需求",
                       "--type", "delivery", "--acceptance", "单测通过")
        ctx2 = self.call("task", "context", t2["id"])
        self.assertNotIn("work_rules", ctx2)
        self.assertEqual([r["name"] for r in ctx2["repo_details"]], ["other-api"])

    def test_source_and_index_symlinks_are_rejected(self):
        outside = self.root / "out"
        outside.mkdir()
        (self.home / "tasks").symlink_to(outside)
        self.call(
            "task", "list", code=2, error="UNSAFE_PATH")
        (self.home / "tasks").unlink()
        self.index.unlink(missing_ok=True)
        self.index.symlink_to(outside / "other")
        self.call("index", "rebuild", code=2, error="UNSAFE_PATH")
        self.assertEqual(list(outside.iterdir()), [])

    def test_index_recovers_and_tracks_edits(self):
        idea = self.call("idea", "create", "--title", "排查缓存超时", data={"body": "Task Overview"})
        for action in ("create", "delete", "corrupt", "rebuild"):
            if action == "delete":
                self.index.unlink()
            if action == "corrupt":
                self.index.write_bytes(b"bad database")
            if action == "rebuild":
                self.assertEqual(self.call("index", "rebuild")["records"], 1)
            self.assertEqual(self.call("search", "-q", "缓存超时")["items"][0]["id"], idea["id"])
            self.assertEqual(self.call("idea", "list", "--query", "ovERview")["items"][0]["id"], idea["id"])
        path = next((self.home / "ideas").glob("*.md"))
        path.write_text(path.read_text().replace("缓存超时", "访问过慢"))
        self.assertFalse(self.call("search", "-q", "缓存超时")["items"])
        self.assertTrue(self.call("search", "-q", "过慢")["items"])
        path.unlink()
        self.assertEqual(self.call("idea", "list")["items"], [])

    def test_corrupt_source_never_causes_silent_overwrite(self):
        self.call("idea", "create", "--title", "保留我")
        path = next((self.home / "ideas").glob("*.md"))
        path.write_text("bad metadata")
        self.call("index", "rebuild", code=2, error="INVALID_DATA")
        self.assertEqual(path.read_text(), "bad metadata")

    def test_pagination_and_scope(self):
        for i in range(3):
            self.call("idea", "create", "--repo", "backend", "--title", f"idea{i}")
        first = self.call("idea", "list", "--repo", "backend", "--limit", 2)
        second = self.call("idea", "list", "--offset", first["next_offset"])
        self.assertEqual([i["title"] for i in first["items"] + second["items"]], ["idea2", "idea1", "idea0"])
        self.assertIsNone(second["next_offset"])
        self.assertFalse(self.call("idea", "list", "--repo", "admin")["items"])


class Records(CLI):
    def test_duplicate_input_fields_are_rejected(self):
        p = self.raw("idea", "create", "--title", "x", "--input", "-", payload='{"body":"a","body":"b"}')
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["error"]["code"], "INVALID_INPUT")

    def test_issue_dedup_decision_and_association(self):
        args = ("issue", "record", "--title", "Timeout", "--fingerprint", "scope", "--repo", "backend")
        issue = self.call(*args)
        iid = issue["id"]
        self.assertTrue(self.call(*args)["duplicate"])
        task = self.task("--link", iid)
        self.assertEqual(self.call("task", "context", "--issue", iid)["task"]["id"], task["id"])
        self.assertEqual(self.call("issue", "show", iid)["referenced_by"][0]["id"], task["id"])
        self.assertTrue(self.call("task", "link", task["id"], "--link", iid, "--rev", 1)["unchanged"])
        self.call("issue", "decide", iid, "--rev", 1, "--status", "cancelled", "--reason", "不处理")
        observed = self.call("issue", "observe", iid, "--rev", 2, "--note", "再次命中")
        self.assertEqual(observed["status"], "cancelled")
        self.assertEqual(len(self.call("issue", "history", iid)), 1)
        self.assertEqual(self.call(*args)["status"], "cancelled")
        self.assertEqual(self.call("dashboard")["issue"]["count"], 0)

    def test_retry_rebuild_and_compare_and_swap(self):
        t = self.task("--key", "first")
        self.call("index", "rebuild")
        self.assertEqual(self.task("--key", "first")["id"], t["id"])
        self.call("idea", "create", "--title", "冲突", "--key", "first", code=3, error="CONFLICT")
        cmd = ("task", "advance", t["id"], "--rev", 1)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda value: self.raw(*cmd, "--decision", value), ["a", "b"]))
        self.assertEqual(sorted(p.returncode for p in results), [0, 3])
        self.assertEqual(self.call("task", "show", t["id"])["rev"], 2)

    def test_keyed_revision_updates_survive_reindex(self):
        task = self.task("--key", "start")
        command = ("task", "advance", task["id"], "--rev", 1, "--decision", "已采用", "--key", "second")
        self.assertEqual(self.call(*command)["rev"], 2)
        self.call("index", "rebuild")
        self.assertTrue(self.call(*command)["replayed"])
        self.assertEqual(self.call("task", "show", task["id"])["decisions"], ["已采用"])
        self.call(*command[:-2], "--key", "other", code=3, error="CONFLICT")

    def test_review_completion_and_ambiguity(self):
        t = self.task("--branch", "one", kind="review")["id"]
        self.task(title="另一件事")
        self.call("task", "resolve", code=2, error="AMBIGUOUS")
        self.assertEqual(self.call("task", "resolve", "--branch", "one")["id"], t)
        self.assertEqual(self.call("task", "context", "--branch", "one",
                                   "--repo", "demo-backend-core")["task"]["id"], t)
        self.call("task", "complete", t, "--rev", 1, code=4)
        self.call("task", "advance", t, "--rev", 1, "--conclusion", "已交付独立评审结论")
        self.assertEqual(self.call("task", "complete", t, "--rev", 2)["status"], "done")
        self.call("task", "advance", t, "--rev", 3, "--stage", "verifying", code=2, error="READ_ONLY")

    def test_plan_history_and_sections(self):
        p = self.call("plan", "create", "--title", "方案", data={"body": "## 验收\n第一版\n## 范围\nScope"})["id"]
        self.call("plan", "confirm", p, "--rev", 1)
        self.call("plan", "revise", p, "--rev", 2, "--section", "验收", data={"body": "第二版"})
        self.assertEqual(self.call("plan", "show", p)["status"], "draft")
        self.assertEqual(self.call("plan", "show", p, "--version", 1, "--section", "验收")["body"], "第一版")
        self.assertEqual(self.call("plan", "show", p, "--section", "验收")["body"], "第二版")
        self.assertEqual(self.call("plan", "show", p, "--section", "范围")["body"], "Scope")
        self.call("plan", "archive", p, "--rev", 3, "--reason", "取消")
        self.assertEqual(self.call("plan", "show", p)["status"], "archived")

class Evidence(CLI):
    def test_pinned_cases_compare_and_handoff(self):
        ref = self.case()
        cid = ref.split("@")[0]
        self.call("case", "suite", "scope", "--case", ref)
        t = self.task("--link", ref, "--candidate", "first", kind="replay")["id"]
        self.assertEqual(self.call("case", "recommend", "--task", t, "--tag", "scope")[0]["id"], cid)
        run = ("verify", "run", "--task", t, "--suite", "scope@1", "--dataset", "synthetic-scope",
               "--baseline", "base", "--config", "synthetic-v1")
        self.call(*run, "--dry-run")
        self.assertFalse((self.home / "summaries").exists())
        first = self.call(*run, code=4)
        self.assertEqual(first["results"][ref]["status"], "fail")
        self.call("task", "complete", t, "--rev", 1, code=4)
        self.call("task", "advance", t, "--rev", 1, "--candidate", "second")
        self.assertFalse(self.call("task", "check", t, code=4)["ready"])
        second = self.call(*run)
        delta = self.call("verify", "compare", first["id"], second["id"])
        self.assertAlmostEqual(delta["rates"][ref]["delta"], -0.015)
        self.call("case", "revise", cid, "--rev", 2, data={"rules": dict(RULE, max_rate=0.01)})
        self.call("case", "publish", cid, "--rev", 3)
        self.call("case", "suite", "scope", "--case", cid + "@2", "--rev", 1)
        self.assertEqual(self.call("case", "show", cid, "--version", 1)["rules"], dict(RULE, hours=0))
        self.assertEqual(self.call("suite", "show", "scope", "--version", 1)["cases"], [ref])
        refs = self.call("case", "show", cid, "--version", 2)["referenced_by"]
        self.assertEqual([r["id"] for r in refs], ["scope"])
        self.index.unlink()
        handoff = self.call("task", "context", env={"WF_TASK": t})
        self.assertTrue(handoff["check"]["ready"])
        self.assertEqual(handoff["check"]["evidence"][ref], second["id"])
        self.assertEqual(self.call("task", "complete", t, "--rev", 2)["status"], "done")

    def test_suite_failure_and_insufficient_baseline_cannot_pass(self):
        a, b = self.case(), self.case(max_rate=0.001)
        task = self.task("--link", a, "--candidate", "second", kind="replay")["id"]
        for baseline in ("short", "base"):
            result = self.call("verify", "run", "--task", task, "--dataset", "synthetic-scope",
                               "--case", a, "--case", b, "--baseline", baseline,
                               "--config", "synthetic-v1", code=4)
            self.assertEqual(result["status"], "unknown" if baseline == "short" else "fail")
            self.assertFalse(self.call("task", "check", task, code=4)["ready"])
            self.call("task", "complete", task, "--rev", 1, code=4)

    def test_coverage_boundaries_and_replacement(self):
        self.enable_human_signoff()
        ref = self.case()
        task = self.gated_task(ref)
        args = ("verify", "record", "--task", task, "--case", ref)
        for changes, status in (({"errors": 20}, "fail"), ({"coverage": False}, "unknown"),
                                ({"total": 0}, "unknown"), ({"errors": 1001}, "unknown"),
                                ({"snapshot": "other"}, "unknown"), ({"failed": True}, "error")):
            sample = dict(SAMPLE, **changes)
            self.assertEqual(self.call(*args, data={"samples": {ref: sample}}, code=4)["status"], status)
        prev = self.call(*args, data={"samples": {ref: {}}}, code=4)["id"]
        self.call(*args, "--supersedes", prev, data={"samples": {ref: SAMPLE}})
        self.call(*args, "--supersedes", prev, data={"samples": {ref: SAMPLE}}, code=3, error="CONFLICT")
        self.assertEqual(self.call("verify", "show", prev)["status"], "unknown")
        check = self.call("task", "check", task, code=4)
        self.assertEqual(check["gaps"], [ref + ":needs_confirmation"])

    def test_invalid_input_stays_out_of_summaries(self):
        args = ("verify", "record", "--env", "prod", "--candidate", "v1")
        self.call(*args, code=2, error="TASK_REQUIRED")
        for data in ({"approved": True}, {"summary": "token=raw-value"}, {"logs": ["private"]}):
            self.call(*args, "--observation", data=data, code=2, error="INVALID_INPUT")
        self.assertFalse((self.home / "summaries").exists())
        obj = self.call(*args, "--observation", data={"summary": "inspection"}, code=4)
        self.assertIsNone(obj["task"])
        self.assertEqual(obj["status"], "unknown")
        self.call("verify", "run", "--dataset", "synthetic-scope", code=2, error="TASK_REQUIRED")

    def test_required_case_and_dataset_must_still_exist(self):
        ref = self.case()
        task = self.task("--link", ref, "--candidate", "second", kind="replay")["id"]
        self.call("verify", "run", "--task", task, "--dataset", "synthetic-scope",
                  "--case", ref, "--baseline", "base", "--config", "synthetic-v1")
        self.assertTrue(self.call("task", "check", task)["ready"])
        for file in (next((self.home / "cases").glob("*.md")),
                     self.home / "config/replays/synthetic-scope.json"):
            content = file.read_text()
            file.unlink()
            self.assertFalse(self.call("task", "check", task, code=4)["ready"])
            self.call("task", "complete", task, "--rev", 1, code=4)
            file.write_text(content)
        self.assertTrue(self.call("task", "check", task)["ready"])

    def test_signed_off_summary_is_invalidated_by_replacement(self):
        self.enable_human_signoff()
        ref = self.case()
        task = self.gated_task(ref)
        args = ("verify", "record", "--task", task, "--case", ref)
        old = self.call(*args, data={"samples": {ref: SAMPLE}})
        review = self.call("task", "check", task, code=4)["review_digest"]
        self.assertTrue(review)
        location = self.home / "config/reviews" / (task + ".json")
        location.parent.mkdir()
        location.write_text(json.dumps({"digest": review}))
        self.assertTrue(self.call("task", "check", task)["ready"])
        self.call(*args, "--supersedes", old["id"], data={"samples": {ref: dict(SAMPLE, errors=6)}})
        self.call("task", "complete", task, "--rev", 2, code=4)

    def test_time_window_and_compare_guards(self):
        ref = self.case(hours=24)
        args = ("verify", "record", "--observation", "--env", "prod", "--candidate", "v1", "--case", ref)
        start = "2025-01-01T00:00:00+00:00"
        partial = dict(SAMPLE, deployed=start, **{"from": start, "to": "2025-01-01T23:00:00Z"})
        a = self.call(*args, data={"samples": {ref: partial}}, code=4)
        b = self.call(*args, data={"samples": {ref: dict(partial, to="2025-01-02T00:00:00Z")}})
        self.call("verify", "compare", a["id"], b["id"], code=2, error="NOT_COMPARABLE")
        self.assertEqual(b["status"], "pass")

    def test_changed_case_set_and_zero_tolerance(self):
        old = self.case()
        rule = {k: v for k, v in RULE.items() if k != "max_rate"}
        case = self.call("case", "create", "--title", "结构一致性", "--repo", "backend",
                         data={"rules": dict(rule, max_errors=0), "body": "协议对比，不能有任何差异"})
        cid = case["id"]
        self.call("case", "publish", cid, "--rev", 1, "--key", "publish")
        task = self.task("--link", old, "--candidate", "current")["id"]
        updated = self.call("task", "advance", task, "--rev", 1, "--case", cid + "@1")
        self.assertEqual(updated["cases"], [cid + "@1"])
        self.assertEqual(updated["acceptance_rev"], 1)
        self.assertEqual(updated["scope_rev"], 1)
        args = ("verify", "record", "--task", task, "--case", cid + "@1")
        self.call(*args, data={"samples": {cid + "@1": dict(SAMPLE, errors=1)}}, code=4)
        self.assertEqual(self.call(*args, data={"samples": {cid + "@1": dict(SAMPLE, errors=0)}})["status"],
                         "pass")

    def test_observation_gap_overrides_green_sample(self):
        ref = self.case()
        data = {"samples": {ref: SAMPLE},
                "window": {"from": "2025-01-01T00:00:00Z", "to": "2025-01-02T00:00:00Z", "coverage": False}}
        result = self.call("verify", "record", "--env", "prod", "--candidate", "v1",
                           "--observation", "--case", ref, data=data, code=4)
        self.assertEqual(result["status"], "unknown")

    def test_missing_suite_and_changed_acceptance(self):
        ref = self.case()
        task = self.task("--link", ref, "--candidate", "second", kind="replay")["id"]
        args = ("verify", "run", "--task", task, "--baseline", "base",
                "--config", "synthetic-v1", "--dataset", "synthetic-scope")
        self.call(*args, "--suite", "missing@1", code=2, error="NOT_FOUND")
        self.call(*args, "--case", ref)
        self.assertTrue(self.call("task", "check", task)["ready"])
        self.call("task", "advance", task, "--rev", 1, "--acceptance", "另行核实")
        self.assertFalse(self.call("task", "check", task, code=4)["ready"])
        self.call(*args, "--case", ref, "--env", "prod", code=2, error="INVALID_INPUT")


class MigrationGuards(CLI):
    def test_no_dual_reads_or_generic_import(self):
        old = self.root / "work/issues"
        old.mkdir()
        (old / "open.md").write_text("DO_NOT_IMPORT")
        self.assertEqual(self.call("search", "--query", "DO_NOT_IMPORT")["items"], [])
        for args in (("legacy", "inventory"), ("migrate",), ("issue", "record", "--id", "LEGACY-001")):
            self.invoke(*args, code=2, error="INVALID_INPUT")

    def test_cannot_close_active_work_or_resolve_with_review(self):
        issue = self.call("issue", "record", "--title", "异常", "--repo", "backend")["id"]
        plan = self.call("plan", "create", "--title", "优化", data={"body": "优化方案说明"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        task = self.task("--link", plan, "--link", issue, kind="review")["id"]
        self.invoke("work", "archive", "demo", "--rev", 1, code=4)
        archive = ("plan", "archive", plan, "--reason", "已评审", "--rev", 2)
        resolve = ("issue", "decide", issue, "--rev", 1, "--status", "resolved", "--reason", "已修")
        self.invoke(*archive, code=4)
        self.invoke(*resolve, code=4)
        self.call("task", "advance", task, "--rev", 1, "--conclusion", "待修复")
        self.call("task", "complete", task, "--rev", 2)
        self.call(*archive)
        self.invoke(*resolve, code=4)

    def test_retirement_blocks_new_pins_and_suite_runs(self):
        ref = self.case()
        self.call("case", "suite", "regression", "--case", ref)
        self.call("case", "retire", ref.split("@")[0], "--rev", 2, "--reason", "已停用")
        self.assertEqual(self.call("case", "show", ref.split("@")[0], "--version", 1)["version"], 1)
        for args in (("task", "create", "--repo", "backend", "--title", "修复", "--acceptance", "回归",
                      "--link", ref), ("case", "suite", "bad", "--case", ref),
                     ("verify", "record", "--observation", "--env", "dev", "--candidate", "abc",
                      "--suite", "regression@1")):
            self.invoke(*args, code=2, error="INVALID_STATE")

    def test_blocked_run_invalidates_approved_result(self):
        self.enable_human_signoff()
        ref = self.case()
        task = self.gated_task(ref)
        args = ("verify", "record", "--task", task)
        self.call(*args, "--case", ref, data={"samples": {ref: SAMPLE}})
        review = self.call("task", "check", task, code=4)["review_digest"]
        location = self.home / "config/reviews" / (task + ".json")
        location.parent.mkdir()
        location.write_text(json.dumps({"digest": review}))
        self.assertTrue(self.call("task", "check", task)["ready"])
        self.invoke(*args, data={"summary": "blocked"}, code=4)
        self.assertIn("blocked_run", self.call("task", "check", task, code=4)["gaps"])
        self.invoke("task", "complete", task, "--rev", 2, code=4)

    def test_feedback_and_idea_lifecycle(self):
        fb = self.call("feedback", "record", "--title", "缺少帮助")["id"]
        self.call("feedback", "archive", fb, "--rev", 1, "--reason", "已更新")
        idea = self.call("idea", "create", "--title", "新思路")["id"]
        plan = self.call("plan", "create", "--title", "改进", "--link", idea)["id"]
        self.call("idea", "promote", idea, "--plan", plan, "--rev", 1)
        self.assertEqual(self.call("dashboard")["idea"]["count"], 0)

    def test_operations_preview_and_work_boundary(self):
        t = self.task()["id"]
        for cmd in (("gate", "run", "backend", "/missing", "--task", t), ("env", "test", "backend", "/missing",
                    "--task", t, "--unit-only", "--pattern", "DemoTest"), ("worktree", "remove", "backend", "/missing"),
                    ("retro", "remind"), ("env", "start", "cross-repo")):
            self.assertTrue(self.invoke(*cmd, "--dry-run")["dry_run"])
        self.invoke("gate", "run", "backend", "/tmp", "--it-only", code=2, error="INVALID_INPUT")
        self.invoke("worktree", "add", "web", "demo", "--dry-run", code=2, error="READ_ONLY")
        lab_cfg = self.root / "work/lab/config"
        lab_cfg.mkdir(parents=True)
        shutil.copy2(self.home / "config/repos.json", lab_cfg / "repos.json")
        self.call("work", "create", "lab", "--repo", "admin")
        self.invoke("env", "start", "cross-repo", "--work", "lab", "--dry-run", code=2, error="REPO_NOT_FOUND")
        self.assertFalse((self.root / ".local").exists())

    def test_fixed_tool_refuses_to_echo_raw_output(self):
        script = self.scripts / "worktree.sh"
        script.write_text("echo DO_NOT_ECHO >&2\necho DO_NOT_ECHO\nexit 1\n")
        result = self.invoke("worktree", "list", code=4)
        self.assertNotIn("DO_NOT_ECHO", str(result))
        script.write_text('echo "$WF_WORK:$1:$2"\n')
        self.assertEqual(self.call("worktree", "list", "backend")["summary"], "demo:list:backend")

    def test_empty_alias_never_means_all_repos(self):
        self.invoke("worktree", "prune", "", "--dry-run", code=2, error="REPO_NOT_FOUND")

    def test_review_without_candidate_honours_blocked_run(self):
        task = self.task(kind="review")["id"]
        self.call("task", "advance", task, "--conclusion", "审阅完成", "--rev", 1)
        self.invoke("verify", "record", "--task", task, "--candidate", "v1",
                    data={"summary": "blocked"}, code=4)
        self.assertIn("blocked_run", self.call("task", "check", task, code=4)["gaps"])
        self.invoke("task", "complete", task, "--rev", 2, code=4)

    def test_resolve_by_pr_and_commit(self):
        t = self.task("--pr", 99, "--candidate", "abc123456")
        self.assertEqual(self.call("task", "resolve", "--pr", 99)["id"], t["id"])
        self.call("task", "advance", t["id"], "--pr", 100, "--rev", 1)
        self.invoke("task", "resolve", "--pr", 99, code=2, error="NOT_FOUND")
        context = self.call("task", "context", "--commit", "abc1234", "--repo", "backend")
        self.assertEqual(context["task"]["pr"], 100)


    def test_dashboard_marks_stale_items(self):
        from datetime import datetime, timedelta, timezone
        fresh = self.call("plan", "create", "--title", "新方案")["id"]
        old_plan = self.call("plan", "create", "--title", "停滞方案")["id"]
        old_issue = self.call("issue", "record", "--repo", "backend", "--title", "陈旧问题")["id"]
        now_utc = datetime.now(timezone.utc)
        for path, stamp in (
            (self.home / "plans" / f"{old_plan}.md", (now_utc - timedelta(days=40)).date().isoformat()),
            (self.home / "issues" / f"{old_issue}.md", (now_utc - timedelta(days=10)).isoformat(timespec="microseconds")),
        ):
            raw = path.read_text(encoding="utf-8")
            head, sep, body = raw.partition("\n---\n")
            meta = json.loads(head.removeprefix("---\n"))
            meta["updated"] = stamp
            path.write_text("---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + sep + body,
                            encoding="utf-8")
        self.call("index", "rebuild")
        dash = self.call("dashboard")
        self.assertEqual(dash["stale"]["threshold_days"], 7)
        self.assertEqual([item["id"] for item in dash["stale"]["items"]], [old_plan, old_issue])
        self.assertGreaterEqual(dash["stale"]["items"][0]["stale_days"], 39)
        self.assertGreaterEqual(dash["stale"]["items"][1]["stale_days"], 10)
        self.assertNotIn(fresh, [item["id"] for item in dash["stale"]["items"]])
        dash30 = self.call("dashboard", "--stale-days", 30)
        self.assertEqual(dash30["stale"]["threshold_days"], 30)
        self.assertEqual([item["id"] for item in dash30["stale"]["items"]], [old_plan])
        self.invoke("dashboard", "--stale-days", 0, code=2, error="INVALID_INPUT")

    def test_cli_telemetry_and_retro_stats(self):
        shutil.copy2(ROOT / "scripts/retro.py", self.scripts)
        # 正常失败与任务完成写入脱敏 events.jsonl，--dry-run 不写入
        t = self.task(kind="review", title="SECRET_TITLE_XYZ")["id"]
        self.invoke("task", "complete", t, "--rev", 1, "--dry-run", code=4)
        events_path = self.root / ".local/retro/events.jsonl"
        self.assertFalse(events_path.exists())

        self.invoke("task", "check", t, code=4)
        # 常规查重未命中（task resolve NOT_FOUND）与观测留痕（verify record unknown）不计入失败遥测
        self.invoke("task", "resolve", "--query", "never-matched-task-xyz", code=2, error="NOT_FOUND")
        self.call("verify", "record", "--observation", "--env", "prod", "--candidate", "v1",
                  data={"summary": "observation"}, code=4)
        self.call("task", "advance", t, "--conclusion", "SECRET_CONCLUSION_XYZ", "--rev", 1)
        self.call("task", "complete", t, "--rev", 2)

        raw = events_path.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_TITLE_XYZ", raw)
        self.assertNotIn("SECRET_CONCLUSION_XYZ", raw)
        stats = self.call("retro", "stats", "--days", 14)
        self.assertEqual(stats["total_events"], 2)
        self.assertEqual(stats["failures"], 1)
        self.assertEqual(stats["top_errors"], [{"cmd": "task check", "error": "INCOMPLETE", "count": 1}])
        self.assertEqual(stats["top_gaps"], [{"gap": "missing_conclusion", "count": 1}])
        self.assertEqual(stats["completed_tasks"]["total"], 1)
        self.assertEqual(stats["completed_tasks"]["avg_rev"], 3.0)
        # 真正验收失败（verify record status=fail）仍计入失败遥测
        ref = self.case()
        gt = self.gated_task(ref)
        self.call("verify", "record", "--task", gt, "--case", ref,
                  data={"samples": {ref: dict(SAMPLE, errors=20)}}, code=4)
        stats2 = self.call("retro", "stats", "--days", 14)
        self.assertEqual(stats2["failures"], 2)
        self.assertTrue(any(item["cmd"] == "verify record" and item["error"] == "INCOMPLETE"
                            for item in stats2["top_errors"]))
        self.invoke("retro", "stats", "--days", 0, code=2, error="INVALID_INPUT")


if __name__ == "__main__":
    unittest.main()
