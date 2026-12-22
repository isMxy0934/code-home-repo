"""用真实 CLI 验证范围变更、复发和增量验收。"""
import json

from test_workflow_cli import CLI, SAMPLE


class TaskScope(CLI):
    def test_block_survives_scope_changes_and_same_text(self):
        uid = self.task(kind="review")["id"]
        self.call("task", "advance", uid, "--rev", 1, "--conclusion", "已核查")
        args = ("verify", "record", "--task", uid, "--candidate", "v1")
        block = self.call(*args, data={"summary": "blocked"}, code=4)
        ref = self.case()
        self.call("task", "link", uid, "--rev", 2, "--link", ref)
        self.assertTrue(self.call("task", "link", uid, "--rev", 3, "--link", ref)["unchanged"])
        same = self.call("task", "advance", uid, "--rev", 3, "--acceptance", "超时率低于 2%")
        self.assertTrue(same["unchanged"])
        self.call("task", "advance", uid, "--rev", 3, "--level", "standard")
        self.assertIn("blocked_run", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*args, "--supersedes", block["id"], data={"summary": "review"}, code=4)
        self.assertTrue(self.call("task", "check", uid)["ready"])

    def test_incremental_evidence_and_signoff(self):
        a, b = self.case(), self.case()
        uid = self.gated_task(a)
        args = ("verify", "record", "--task", uid, "--case")
        first = self.call(*args, a, data={"samples": {a: SAMPLE}})
        check = ("task", "check", uid)
        review = self.call(*check, code=4)["review_digest"]
        path = self.home / "config/reviews" / (uid + ".json")
        path.parent.mkdir()
        path.write_text(json.dumps({"digest": review}))
        self.call("task", "advance", uid, "--rev", 2, "--pr", 123)
        self.assertTrue(self.call(*check)["ready"])
        self.call("task", "link", uid, "--link", b, "--rev", 3)
        pending = self.call(*check, code=4)
        self.assertEqual(pending["evidence"], {a: first["id"]})
        self.assertCountEqual(pending["gaps"], [b + ":missing_evidence", "missing_code_review"])
        self.call(*args, b, data={"samples": {b: SAMPLE}})
        self.call("task", "advance", uid, "--rev", 4, *self.review_flags(uid, reviewer="host:scope-b"))
        self.assertNotEqual(self.call(*check, code=4)["review_digest"], review)
        cid = b.split("@")[0]
        self.call("case", "revise", cid, "--rev", 2, data={"body": "新版"})
        self.call("case", "publish", cid, "--rev", 3)
        advance = ("task", "advance", uid)
        self.call(*advance, "--rev", 5, "--case", a, "--case", cid + "@2")
        self.assertCountEqual(self.call(*check, code=4)["gaps"], [cid + "@2:missing_evidence", "missing_code_review"])
        self.call(*advance, "--rev", 6, "--case", a)
        self.call("task", "advance", uid, "--rev", 7, *self.review_flags(uid, reviewer="host:scope-a"))
        self.assertNotEqual(self.call(*check, code=4)["review_digest"], review)
        for rev, flag, value in ((8, "--acceptance", "新标准"), (9, "--env", "test"), (10, "--candidate", "other")):
            self.call(*advance, "--rev", rev, flag, value)
            self.assertEqual(self.call(*check, code=4)["evidence"], {})
            self.call(*args, a, data={"samples": {a: SAMPLE}})

    def test_fixed_suite_and_replay_batch(self):
        a, b = self.case(), self.case()
        self.call("case", "suite", "search", "--case", a)
        task = self.task("--suite", "search@1", "--link", a, "--candidate", "second", kind="replay")
        self.assertEqual(task["cases"], [a])
        uid = task["id"]
        self.call("case", "suite", "search", "--rev", 1, "--case", a, "--case", b)
        self.assertEqual(self.call("task", "show", uid)["cases"], [a])
        self.assertEqual(self.call("suite", "show", "search", "--version", 1)["referenced_by"][0]["id"], uid)
        run = ("verify", "run", "--task", uid, "--dataset", "synthetic-scope", "--config", "synthetic-v1",
               "--baseline", "base")
        self.call(*run, "--suite", "search@1")
        linked = self.call("task", "link", uid, "--rev", 1, "--suite", "search@2")
        self.assertEqual(linked["cases"], [a, b])
        changed = self.call("task", "advance", uid, "--rev", 2, "--suite", "search@2", "--stage", "verifying")
        self.assertEqual(changed["suites"], ["search@2"])
        self.call(*run, "--case", b)
        self.assertIn("inconsistent_runs", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*run, "--suite", "search@2")
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.call("task", "create", "--repo", "admin", "--title", "越界", "--suite", "search@1",
                  code=2, error="INVALID_INPUT")
        self.call("case", "retire", a.split("@")[0], "--rev", 2, "--reason", "停用")
        self.call("task", "link", uid, "--rev", 3, "--suite", "search@1", code=2, error="INVALID_STATE")

    def test_recurrence_priority_and_cancelled(self):
        args = ("issue", "record", "--repo", "backend", "--title", "超时", "--priority", "P3")
        old = self.call(*args)["id"]
        tree = self.gate_fixture()
        uid = self.task("--link", old, "--branch", "demo")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        self.call("task", "complete", uid, "--rev", 2)
        close = ("--status", "resolved", "--reason", "已交付", "--rev", 1)
        self.call("issue", "decide", old, *close)
        new = self.call(*args, "--key", "recur")
        self.assertEqual(new["recurrence_of"], old)
        self.assertNotEqual(new["id"], old)
        self.assertTrue(self.call(*args, "--key", "recur")["replayed"])
        self.assertEqual(self.call(*args)["id"], new["id"])
        iid = new["id"]
        self.call("issue", "decide", iid, *close, code=4)
        self.call("issue", "observe", iid, "--rev", 1, "--note", "范围扩大")
        update = ("--priority", "P1", "--reason", "影响生产")
        self.call("issue", "update", old, "--rev", 2, *update, code=2, error="INVALID_STATE")
        self.call("issue", "update", iid, "--rev", 1, *update, code=3, error="CONFLICT")
        doc = self.call("issue", "update", iid, "--rev", 2, *update)
        self.assertEqual(doc["priority"], "P1")
        self.assertEqual(doc["priority_history"][0]["reason"], "影响生产")
        self.assertEqual(doc["links"], [old])
        self.assertEqual(len(doc["observations"]), 1)
        self.call("issue", "decide", iid, "--rev", 3, "--status", "cancelled", "--reason", "暂不处理")
        self.assertTrue(self.call(*args)["requires_reason"])
        newest = self.call(*args, "--reason", "收到新的投诉")
        self.assertEqual(newest["recurrence_of"], iid)
        self.assertEqual(self.call("issue", "show", iid)["status"], "cancelled")
        self.task("--link", newest["id"])

    def test_issue_external_fix_resolution_guards_and_success(self):
        issue = self.call("issue", "record", "--repo", "backend", "--title", "历史线上异常", "--priority", "P2")["id"]
        # 缺 delivery Task 且未提供外部依据时，返回明确引导与 external_fix_supported
        err = self.invoke("issue", "decide", issue, "--rev", 1, "--status", "resolved", "--reason", "已修",
                          code=4, error="INCOMPLETE")
        self.assertTrue(err["error"].get("external_fix_supported"))
        self.assertIn("--external-fix", err["error"]["message"])
        # 非 resolved 状态禁止携带 --external-fix / --verify
        self.invoke("issue", "decide", issue, "--rev", 1, "--status", "observing", "--reason", "观察",
                    "--external-fix", "PR #1", code=2, error="INVALID_INPUT")
        # 仅传其一被拒
        self.invoke("issue", "decide", issue, "--rev", 1, "--status", "resolved", "--reason", "已修",
                    "--external-fix", "PR #1", code=2, error="INVALID_INPUT")
        # 构造各类不合规 VER：dev 观测、coverage=False、已更正、无关任务
        win_ok = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z", "coverage": True}
        win_bad = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z", "coverage": False}
        ver_dev = self.call("verify", "record", "--observation", "--env", "dev", "--candidate", "c1",
                            data={"summary": "inspection", "window": win_ok}, code=4)["id"]
        ver_inc = self.call("verify", "record", "--observation", "--env", "prod", "--candidate", "c1",
                            data={"summary": "inspection", "window": win_bad}, code=4)["id"]
        ver_sup = self.call("verify", "record", "--observation", "--env", "prod", "--candidate", "c1",
                            "--supersedes", ver_inc, data={"summary": "inspection", "window": win_ok}, code=4)["id"]
        other_task = self.task("--env", "prod", "--candidate", "c1", title="其他任务")["id"]
        ver_other = self.call("verify", "record", "--task", other_task, "--env", "prod", "--candidate", "c1",
                              data={"summary": "inspection", "window": win_ok}, code=4)["id"]
        for bad_ver in (ver_dev, ver_inc, ver_other):
            self.invoke("issue", "decide", issue, "--rev", 1, "--status", "resolved", "--reason", "已修",
                        "--external-fix", "PR #1482 / c1", "--verify", bad_ver, code=4, error="INCOMPLETE")
        # 存在未关闭任务时，即使传了有效 prod 观测也不得结案
        open_task = self.task("--link", issue, kind="investigation", title="排查任务")["id"]
        self.invoke("issue", "decide", issue, "--rev", 1, "--status", "resolved", "--reason", "已修",
                    "--external-fix", "PR #1482 / c1", "--verify", ver_sup, code=4, error="INCOMPLETE")
        self.call("task", "advance", open_task, "--rev", 1, "--conclusion", "外部 PR 已修复")
        self.call("task", "complete", open_task, "--rev", 2)
        # 有效 prod 完整窗口观测 + --external-fix 合法结案并落盘溯源
        closed = self.call("issue", "decide", issue, "--rev", 1, "--status", "resolved",
                           "--reason", "连续 24h 零复现", "--external-fix", "PR #1482 / c1", "--verify", ver_sup)
        self.assertEqual(closed["status"], "resolved")
        self.assertEqual(closed["resolution"], {
            "source": "external", "external_fix": "PR #1482 / c1", "verifications": [ver_sup],
        })
        self.assertIn(ver_sup, closed["links"])
        # 已关联非取消的本机 delivery Task 但证据无效时，禁止借 --external-fix 绕过
        issue2 = self.call("issue", "record", "--repo", "backend", "--title", "本地交付异常", "--priority", "P2")["id"]
        tree = self.gate_fixture()
        tid2 = self.task("--link", issue2, "--branch", "demo", title="本地交付任务")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(tid2, tree))
        self.call("task", "complete", tid2, "--rev", 2)
        # 篡改任务使证据不再 ready（删除对应 gate verify）
        gate_ver = self.call("task", "show", tid2)["gates"]["backend"]
        (self.home / "summaries" / (gate_ver + ".md")).unlink()
        self.invoke("issue", "decide", issue2, "--rev", 1, "--status", "resolved", "--reason", "绕过",
                    "--external-fix", "PR #999", "--verify", ver_sup, code=4, error="INCOMPLETE")
        # Bug 1: Issue 主动 --link 未完成 Task 时必须阻塞结案
        active_task = self.task("--branch", "demo", title="主动关联任务")["id"]
        issue3 = self.call("issue", "record", "--repo", "backend", "--title", "反向关联异常",
                           "--link", active_task)["id"]
        ver_fresh = self.call("verify", "record", "--observation", "--env", "prod", "--candidate", "c2",
                              data={"summary": "inspection", "window": win_ok}, code=4)["id"]
        self.invoke("issue", "decide", issue3, "--rev", 1, "--status", "resolved", "--reason", "已修",
                    "--external-fix", "PR #100", "--verify", ver_fresh, code=4, error="INCOMPLETE")
        # Bug 2: 复发 Issue 不能复用前次结案或早于复发时间的旧 VER
        recur = self.call("issue", "record", "--repo", "backend", "--title", "历史线上异常", "--priority", "P2")["id"]
        self.invoke("issue", "decide", recur, "--rev", 1, "--status", "resolved", "--reason", "复用旧观测",
                    "--external-fix", "PR #1482", "--verify", ver_sup, code=4, error="INCOMPLETE")
        # Bug 3: Admin 用例的观测通过摘要不能用来关闭 Backend 问题
        admin_case = self.call("case", "create", "--repo", "admin", "--title", "Admin 检查",
                               data={"body": "检查页面", "rules": {"runner": "checklist-v1"}})["id"]
        self.call("case", "publish", admin_case, "--rev", 1)
        admin_ref = admin_case + "@1"
        ver_admin = self.call("verify", "record", "--observation", "--env", "prod", "--candidate", "c3",
                              "--case", admin_ref, data={"samples": {admin_ref: {"status": "pass"}}})["id"]
        self.invoke("issue", "decide", recur, "--rev", 1, "--status", "resolved", "--reason", "跨仓用例",
                    "--external-fix", "PR #200", "--verify", ver_admin, code=4, error="INCOMPLETE")

    def test_task_context_includes_pinned_case_rules_and_issue_show_recent(self):
        ref = self.case(hours=24)
        cid = ref.split("@")[0]
        # 修订草稿规则后，task context 仍应返回绑定版本的固定 rules
        self.call("case", "revise", cid, "--rev", 2, data={
            "body": "新版草稿",
            "rules": {"metric": "timeout", "min_samples": 500, "max_rate": 0.01, "snapshot": "s2", "hours": 48},
        })
        tid = self.task("--link", ref, title="附带规则测试")["id"]
        ctx = self.call("task", "context", tid)
        case_entry = next(item for item in ctx["related"] if item["ref"] == ref)
        self.assertEqual(case_entry["rules"]["hours"], 24)
        self.assertEqual(case_entry["rules"]["max_rate"], 0.02)
        # issue show --recent 仅返回最近 N 条 observations 并保留总数
        iid = self.call("issue", "record", "--repo", "backend", "--title", "长周期观察")["id"]
        for i in range(1, 5):
            self.call("issue", "observe", iid, "--rev", i, "--note", f"obs-{i}")
        full = self.call("issue", "show", iid)
        self.assertEqual(len(full["observations"]), 4)
        self.assertNotIn("observations_total", full)
        recent = self.call("issue", "show", iid, "--recent", 2)
        self.assertEqual(recent["observations_total"], 4)
        self.assertEqual([o["note"] for o in recent["observations"]], ["obs-3", "obs-4"])
        self.invoke("issue", "show", iid, "--recent", 0, code=2, error="INVALID_INPUT")
        # --clean 白名单预览通过
        self.call("env", "test", "backend", str(self.root / "backend"), "--task", tid,
                  "--module", "search", "--clean", "--dry-run")

    def test_expand_repo_and_review(self):
        backend, admin = self.gate_fixture(), self.gate_fixture("admin", "ui")
        uid = self.task("--branch", "demo")["id"]
        self.call("gate", "run", "backend", backend, *self.review_flags(uid, backend))
        add = ("task", "advance", uid, "--add-repo")
        self.call(*add, "web", "--rev", 2, code=2, error="READ_ONLY")
        self.call(*add, "unknown", "--rev", 2, code=2, error="REPO_NOT_FOUND")
        result = self.call(*add, "admin", "--rev", 2)
        self.assertEqual(result["level"], "standard")
        self.assertIn("cross_repo", result["risk_factors"])
        self.assertIsNone(result["candidate"])
        self.assertNotIn("code_review", result)
        self.assertTrue(self.call(*add, "admin", "--rev", 3)["unchanged"])
        self.assertIn("admin:missing_gate", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "run", "admin", admin, "--task", uid,
                  *self.review_flags(uid, f"backend={backend}", f"admin={admin}"))
        doc = self.call("task", "show", uid)
        self.assertEqual(set(doc["gates"]), {"backend", "admin"})
        self.assertTrue(doc["candidate"].startswith("build-"))
        # V3：仅有 cross_repo 不强制 Plan，仍要求验收用例；叠加高风险后才要求已确认 Plan。
        check = self.call("task", "check", uid, code=4)
        self.assertNotIn("missing_confirmed_plan", check["gaps"])
        self.assertIn("missing_cases", check["gaps"])
        self.call("task", "advance", uid, "--rev", doc["rev"], "--risk", "auth")
        self.assertIn("missing_confirmed_plan", self.call("task", "check", uid, code=4)["gaps"])

    def test_unrelated_pass_cannot_clear_global_or_hidden_case_block(self):
        uid = self.task(kind="review")["id"]
        self.call("task", "advance", uid, "--rev", 1, "--conclusion", "已核查")
        args = ("verify", "record", "--task", uid, "--candidate", "v1")
        a, b = self.case(), self.case()
        self.call(*args, "--case", a, data={"samples": {a: dict(SAMPLE, failed=True)}}, code=4)
        block = self.call(*args, data={"summary": "blocked"}, code=4)
        self.call(*args, "--case", b, data={"samples": {b: SAMPLE}})
        self.assertIn("blocked_run", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*args, "--supersedes", block["id"], data={"summary": "observation"}, code=4)
        self.assertIn("blocked_run", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*args, "--case", a, data={"samples": {a: SAMPLE}})
        self.assertTrue(self.call("task", "check", uid)["ready"])
