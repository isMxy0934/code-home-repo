"""在隔离工作空间验证更正链、功能验收、环境参数和外部命令诊断。"""
import json
import shutil
import subprocess
import time

from test_workflow_cli import CLI, SAMPLE


class Acceptance(CLI):
    def test_correction_chain_releases_only_effective_blockers(self):
        task = self.task(kind="review")["id"]
        self.call("task", "advance", task, "--conclusion", "已审阅", "--rev", 1)
        args = ("verify", "record", "--task", task, "--candidate", "v1")
        blocked = self.call(*args, data={"summary": "blocked"}, code=4)
        self.assertIn("blocked_run", self.call("task", "check", task, code=4)["gaps"])
        fixed = self.call(*args, "--supersedes", blocked["id"], data={"summary": "observation"}, code=4)
        self.assertEqual(fixed["status"], "unknown")
        self.assertTrue(self.call("task", "check", task)["ready"])
        self.invoke(*args, "--supersedes", blocked["id"], data={"summary": "review"}, code=3, error="CONFLICT")
        again = self.call(*args, "--supersedes", fixed["id"], data={"summary": "blocked"}, code=4)
        ctx = self.call("task", "context", task)
        self.assertEqual([x["id"] for x in ctx["verifications"]], [again["id"]])
        self.assertIn("blocked_run", ctx["check"]["gaps"])
        self.assertEqual(self.call("verify", "show", blocked["id"])["status"], "error")
        self.call("task", "advance", task, "--rev", 2, "--acceptance", "修改标准")
        self.invoke(*args, "--supersedes", again["id"], data={"summary": "review"}, code=2, error="INVALID_INPUT")

    def test_correction_keeps_observation_period(self):
        task = self.task(kind="review")["id"]
        self.call("task", "advance", task, "--conclusion", "已审查", "--rev", 1)
        args = ("verify", "record", "--task", task, "--candidate", "v1")
        window = {"from": "2025-01-01T00:00:00Z", "to": "2025-01-02T00:00:00Z", "coverage": False}
        old = self.call(*args, data={"summary": "blocked", "window": window}, code=4)
        correct = (*args, "--supersedes", old["id"])
        for data in ({"summary": "review"},
                     {"summary": "review", "window": dict(window, to="2025-01-03T00:00:00Z")}):
            self.invoke(*correct, data=data, code=2, error="INVALID_INPUT")
        self.assertIn("blocked_run", self.call("task", "check", task, code=4)["gaps"])
        self.call(*correct, data={"summary": "review", "window": dict(
            window, to="2025-01-02T08:00:00+08:00", coverage=True)}, code=4)
        self.assertTrue(self.call("task", "check", task)["ready"])

    def test_review_requires_same_candidate_and_case_to_clear_a_block(self):
        task = self.task(kind="review")["id"]
        self.call("task", "advance", task, "--conclusion", "有结论", "--rev", 1)
        ref, other = self.checklist(), self.checklist()
        args = ("verify", "record", "--task", task)
        self.call(*args, "--candidate", "v1", "--case", ref, code=4,
                  data={"samples": {ref: {"status": "blocked"}}})
        self.invoke("task", "complete", task, "--rev", 2, code=4)
        for version, case in (("v2", ref), ("v1", other), ("v1", ref)):
            self.call(*args, "--candidate", version, "--case", case, data={"samples": {case: {"status": "pass"}}})
            ready = version == "v1" and case == ref
            self.assertEqual(self.call("task", "check", task, code=0 if ready else 4)["ready"], ready)
        self.call(*args, "--candidate", "v1", data={"summary": "blocked"}, code=4)
        self.call(*args, "--candidate", "v2", "--case", ref, data={"samples": {ref: {"status": "pass"}}})
        self.assertIn("blocked_run", self.call("task", "check", task, code=4)["gaps"])

    def test_corrected_block_preserves_valid_delivery_evidence(self):
        self.enable_human_signoff()
        ref = self.case()
        task = self.gated_task(ref)
        args = ("verify", "record", "--task", task)
        proof = self.call(*args, "--case", ref, data={"samples": {ref: SAMPLE}})
        bad = self.call(*args, data={"summary": "blocked"}, code=4)
        self.call(*args, "--supersedes", bad["id"], data={"summary": "review"}, code=4)
        check = self.call("task", "check", task, code=4)
        self.assertEqual(check["evidence"][ref], proof["id"])
        self.assertEqual(check["gaps"], [ref + ":needs_confirmation"])

    def checklist(self):
        case = self.call("case", "create", "--repo", "backend", "--title", "功能检查",
                         data={"rules": {"runner": "checklist-v1"}, "body": "点击后打开详情"})
        self.call("case", "publish", case["id"], "--rev", 1)
        return case["id"] + "@1"

    def test_checklist_status_and_mixed_suite(self):
        self.enable_human_signoff()
        ref = self.checklist()
        rate = self.case()
        self.call("case", "suite", "mixed", "--case", ref, "--case", rate)
        task = self.gated_task(ref, rate)
        args = ("verify", "record", "--task", task, "--suite", "mixed@1")
        for state, expected in [("not_run", "unknown"), ("blocked", "error"), ("fail", "fail"), ("pass", "pass")]:
            r = self.call(*args, data={"samples": {ref: {"status": state}, rate: SAMPLE}},
                          code=0 if expected == "pass" else 4)
            self.assertEqual(r["status"], expected)
            if state == "fail":
                failed = r["id"]
        compare = self.call("verify", "compare", failed, r["id"])
        self.assertEqual(compare["checks"][ref], {"before": "fail", "after": "pass"})
        self.assertEqual(compare["rates"][rate]["delta"], 0)
        self.assertIn(ref + ":needs_confirmation", self.call("task", "check", task, code=4)["gaps"])
        for sample in ({"status": "pass", "raw": "DO_NOT_ECHO"}, {"status": "yes"}, SAMPLE):
            self.invoke(*args, data={"samples": {ref: sample}}, code=2, error="INVALID_INPUT")
        missing = self.call(*args, data={"samples": {rate: SAMPLE}}, code=4)
        self.assertEqual(missing["results"][ref]["gaps"], ["not_run"])

    def test_versioned_functional_replay(self):
        ref = self.checklist()
        key = ref.split("@")[0]
        self.call("case", "revise", key, "--rev", 2, data={"title": "完整标题"})
        self.call("case", "publish", key, "--rev", 3)
        self.assertEqual(self.call("case", "show", key, "--version", 1)["title"], "功能检查")
        self.assertEqual(self.call("case", "show", key, "--version", 2)["title"], "完整标题")
        # V3：suite show --expand 一次性展开固定版本用例，旧版本不漂移到最新 Case
        self.call("case", "suite", "demo-exp", "--case", key + "@1")
        self.call("case", "suite", "demo-exp", "--rev", 1, "--case", key + "@2")
        plain = self.call("suite", "show", "demo-exp", "--version", 1)
        self.assertNotIn("expanded_cases", plain)
        exp1 = self.call("suite", "show", "demo-exp", "--version", 1, "--expand")
        exp2 = self.call("suite", "show", "demo-exp", "--version", 2, "--expand")
        self.assertEqual([c["title"] for c in exp1["expanded_cases"]], ["功能检查"])
        self.assertEqual([c["ref"] for c in exp1["expanded_cases"]], [key + "@1"])
        self.assertEqual([c["title"] for c in exp2["expanded_cases"]], ["完整标题"])
        self.assertEqual(exp1["expanded_cases"][0]["body"], "点击后打开详情")
        t = self.task("--link", ref, "--candidate", "next", kind="replay")["id"]
        self.call("task", "advance", t, "--stage", "verifying", "--rev", 1)
        path = self.home / "config/replays/checklist.json"
        path.write_text(json.dumps({"config": "default", "versions": {
            "base": {ref: {"status": "fail"}}, "next": {ref: {"status": "pass"}}}}))
        run = self.call("verify", "run", "--task", t, "--case", ref, "--dataset", "checklist", "--baseline", "base")
        self.assertEqual(run["runner"], "checklist-v1")
        self.assertTrue(self.call("task", "check", t)["ready"])
        path.unlink()
        self.assertIn(ref + ":stale_replay", self.call("task", "check", t, code=4)["gaps"])

    def test_write_response_strips_historical_version_body_and_rules(self):
        plan = self.call("plan", "create", "--repo", "backend", "--title", "分阶段方案",
                         data={"body": "## 背景\nV1 方案正文"})
        pid = plan["id"]
        c1 = self.call("plan", "confirm", pid, "--rev", 1)
        self.assertEqual(len(c1["versions"]), 1)
        self.assertEqual(c1["versions"][0]["version"], 1)
        self.assertEqual(c1["versions"][0]["title"], "分阶段方案")
        self.assertTrue(c1["versions"][0].get("published"))
        self.assertNotIn("body", c1["versions"][0])

        r1 = self.call("plan", "revise", pid, "--rev", 2,
                       data={"body": "## 背景\nV2 修订正文"})
        self.assertEqual(len(r1["versions"]), 1)
        self.assertEqual(r1["versions"][0]["version"], 1)
        self.assertEqual(r1["versions"][0]["title"], "分阶段方案")
        self.assertTrue(r1["versions"][0].get("published"))
        self.assertNotIn("body", r1["versions"][0])

        c2 = self.call("plan", "confirm", pid, "--rev", 3)
        self.assertEqual(len(c2["versions"]), 2)
        for idx, entry in enumerate(c2["versions"], start=1):
            self.assertEqual(entry["version"], idx)
            self.assertEqual(entry["title"], "分阶段方案")
            self.assertTrue(entry.get("published"))
            self.assertNotIn("body", entry)

        v1_doc = self.call("plan", "show", pid, "--version", 1)
        v2_doc = self.call("plan", "show", pid, "--version", 2)
        self.assertEqual(v1_doc["body"], "## 背景\nV1 方案正文")
        self.assertEqual(v2_doc["body"], "## 背景\nV2 修订正文")

        case = self.call("case", "create", "--repo", "backend", "--title", "回包瘦身用例",
                         data={"rules": {"runner": "checklist-v1"}, "body": "验证用例说明正文"})
        cid = case["id"]
        pub = self.call("case", "publish", cid, "--rev", 1)
        self.assertEqual(len(pub["versions"]), 1)
        self.assertEqual(pub["versions"][0]["version"], 1)
        self.assertEqual(pub["versions"][0]["title"], "回包瘦身用例")
        self.assertTrue(pub["versions"][0].get("published"))
        self.assertNotIn("body", pub["versions"][0])
        self.assertNotIn("rules", pub["versions"][0])

        cv1 = self.call("case", "show", cid, "--version", 1)
        self.assertEqual(cv1["body"], "验证用例说明正文")
        self.assertEqual(cv1["rules"], {"runner": "checklist-v1"})


class Tools(CLI):
    def setup_env(self):
        self.tree = self.root / "api repo"
        self.tree.mkdir()
        subprocess.run(["git", "init", "-q", str(self.tree)], check=True)
        catalog = self.home / "config/repos.json"
        data = json.loads(catalog.read_text())
        data["repos"] = [dict(data["repos"][0], alias="api", name="demo", path=str(self.tree))]
        catalog.write_text(json.dumps(data))
        self.config = self.home / "config/work.json"
        self.work = dict(schema=1, name="demo", rev=1, repos=["api"], status="active")
        self.config.write_text(json.dumps(self.work))
        self.env["WF_TASK"] = self.call("task", "create", "--repo", "api", "--title", "本地调试")["id"]
        self.folder = self.home / "env/demo/local"
        self.folder.mkdir(parents=True)

    def test_new_alias_defaults_and_configured_arguments(self):
        self.setup_env()
        for action in ("start", "stop", "test", "clear"):
            (self.folder / (action + ".sh")).write_text('test "$1" = --tree && test "$2" = "$WF_EXPECTED"')
            args = [str(self.tree)] if action == "test" else ["--tree", str(self.tree)]
            self.call("env", action, "api", *args, env={"WF_EXPECTED": str(self.tree)})
        self.work["env"] = {"api": {"treeArg": "--project", "url": "http://localhost:3001/demo"}}
        self.config.write_text(json.dumps(self.work))
        (self.folder / "start.sh").write_text('test "$1" = --project || exit 1\nsleep 4 &\necho DO_NOT_ECHO')
        start = time.monotonic()
        result = self.call("env", "start", "api", "--project", str(self.tree))
        self.assertLess(time.monotonic() - start, 3)
        self.assertNotIn("DO_NOT_ECHO", str(result))
        self.assertEqual(result["endpoints"]["api"]["port"], 3001)
        self.work["env"]["api"]["url"] = "https://example.org/secret"
        self.config.write_text(json.dumps(self.work))
        self.invoke("env", "start", "api", "--dry-run", code=2, error="INVALID_DATA")

    def test_cross_repo_and_unexpected_arguments(self):
        self.call("env", "start", "cross-repo", "--tree", "backend=/tmp", "--admin", "/tmp", "--dry-run")
        for options in (["--admin", "/tmp"], ["--tree", "/tmp", "--core", "/missing"]):
            self.invoke("env", "start", "backend", *options, "--dry-run", code=2, error="INVALID_INPUT")

    def test_env_failure_diagnostics_are_bounded_and_sanitized(self):
        self.setup_env()
        for line, expected in [
            ("端口 3050 已被其他进程占用", {"reason": "PORT_IN_USE", "port": 3050}),
            ("src/view.tsx(42,3): error TS2322: DO_NOT_ECHO", {"reason": "COMPILE_FAILED",
             "file": "src/view.tsx", "line": 42, "column": 3, "compiler_code": "TS2322"}),
            ("[ERROR] FooTest.click:33 <<< FAILURE!", {"reason": "TEST_FAILED", "tests": ["FooTest"]}),
            ("not ok 1 - groups match boundary\nsrc/search.test.cjs:18:5\nexpected: <409> but was: <200>",
             {"reason": "TEST_FAILED", "tests": ["groups match boundary"], "file": "src/search.test.cjs",
              "line": 18, "column": 5, "assertion": {"expected": "409", "actual": "200"}}),
        ]:
            (self.folder / "test.sh").write_text(
                f'printf "%080000d" 0\necho\necho "DO_NOT_ECHO" >&2\necho "{line}"\nexit 1\n')
            result = self.invoke("env", "test", "api", self.tree, code=4)
            self.assertNotIn("DO_NOT_ECHO", str(result))
            self.assertEqual(result["error"]["details"], expected)

    def test_protected_files_do_not_echo_secrets(self):
        for path, file in (("docs/note.md", "docs/note.md"), (".env.local", None)):
            (self.scripts / "worktree.sh").write_text(
                f'''echo "工作树包含需保留的文件 '{path}'。请先确认并迁走或处理后重试。" >&2
echo DO_NOT_ECHO
exit 1
''')
            err = self.invoke("worktree", "remove", "backend", "feature", code=4)["error"]
            self.assertEqual(err["details"]["reason"], "WORKTREE_PROTECTED")
            self.assertEqual(err["details"].get("file"), file)
            self.assertNotIn("DO_NOT_ECHO", str(err))

    def test_doctor_releases_lock_before_git(self):
        (self.scripts / "doctor.py").write_text('''from pathlib import Path
import time
Path("checking").touch()
for i in range(500):
    if Path("done").exists():
        break
    time.sleep(.01)
else:
    raise RuntimeError
print("{}")
''')
        proc = subprocess.Popen([self.root / "wf", "doctor", "--local"], cwd=self.root,
                                env=self.env, stdout=subprocess.PIPE)
        try:
            for _ in range(300):
                if (self.root / "checking").exists():
                    break
                time.sleep(.01)
            self.assertTrue((self.root / "checking").exists())
            self.call("dashboard")
            self.assertIsNone(proc.poll())
        finally:
            (self.root / "done").touch()
            proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0)

    def test_verification_skills_lookup_isolation_and_security(self):
        # 在 demo 下同时准备两个功能验证剧本和一个带 helper 的目录
        admin_ver = self.home / "env/demo-admin-web/verification"
        (admin_ver / "search-groups/helpers").mkdir(parents=True)
        (admin_ver / "README.md").write_text("# 验证索引\n- [search-groups](search-groups/SKILL.md)\n")
        (admin_ver / "search-groups/SKILL.md").write_text("# Search Groups\nSTEPS_GROUPS_ONLY\n")
        (admin_ver / "search-groups/helpers/check_state.py").write_text("#!/usr/bin/env python3\nprint('ok')\n")
        (admin_ver / "search-curation").mkdir(parents=True)
        (admin_ver / "search-curation/SKILL.md").write_text("# Curation\nSECRET_OTHER_FEATURE\n")

        # 按需读取只返回目标剧本，不混入其他功能
        idx = self.call("env", "show", "admin", "--topic", "index")
        self.assertEqual(idx["topics"], ["search-curation", "search-groups"])
        got = self.call("env", "show", "admin", "--topic", "search-groups")
        self.assertEqual(got["source"], "verification")
        self.assertEqual(got["helpers"], ["check_state.py"])
        self.assertIn("STEPS_GROUPS_ONLY", got["body"])
        self.assertNotIn("SECRET_OTHER_FEATURE", got["body"])

        # 不同 Work 同名功能互不误配
        lab_cfg = self.root / "work/lab/config"
        lab_cfg.mkdir(parents=True)
        shutil.copy2(self.home / "config/repos.json", lab_cfg / "repos.json")
        self.call("work", "create", "lab", "--repo", "admin")
        lab_ver = self.root / "work/lab/env/demo-admin-web/verification/search-groups"
        lab_ver.mkdir(parents=True)
        (lab_ver / "SKILL.md").write_text("# Lab Groups\nLAB_ONLY_STEPS\n")
        lab_got = self.call("env", "show", "admin", "--topic", "search-groups", "--work", "lab")
        self.assertIn("LAB_ONLY_STEPS", lab_got["body"])
        self.assertNotIn("STEPS_GROUPS_ONLY", lab_got["body"])

        # 不存在的主题、路径穿越、软链接与同名冲突均拒绝
        self.invoke("env", "show", "admin", "--topic", "missing-feature", "--work", "demo", code=2, error="NOT_FOUND")
        self.invoke("env", "show", "admin", "--topic", "../secrets", "--work", "demo", code=2, error="INVALID_INPUT")
        outside = self.root / "outside.md"
        outside.write_text("OUTSIDE_SECRET")
        sym_dir = admin_ver / "sym-topic"
        sym_dir.mkdir()
        (sym_dir / "SKILL.md").symlink_to(outside)
        self.invoke("env", "show", "admin", "--topic", "sym-topic", "--work", "demo", code=2, error="UNSAFE_PATH")
        feat_dir = self.home / "env/demo-admin-web/features"
        feat_dir.mkdir(parents=True)
        (feat_dir / "search-groups.md").write_text("conflict")
        self.invoke("env", "show", "admin", "--topic", "search-groups", "--work", "demo", code=2, error="INVALID_DATA")
