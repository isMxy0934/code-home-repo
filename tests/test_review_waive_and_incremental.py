"""返工增量祖先校验（含分叉回退）、supervised 显式误报豁免（--waive-review 不冒充 pass）、单仓拆期关联多仓 Plan 与大 Diff/方案过胖软告警单测。"""
import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from test_workflow_cli import CLI, SAMPLE  # noqa: E402


class ReviewWaiveAndIncrementalTests(CLI):
    def _commit_file(self, tree, rel_path, content, msg="update"):
        target = Path(tree) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(tree, "add", rel_path)
        self.git(tree, "commit", "-qm", msg)
        return self.git(tree, "rev-parse", "HEAD")

    def test_incremental_range_requires_ancestor_and_falls_back_on_diverged_history(self):
        tree = self.gate_fixture("backend", "feat-inc")
        sha1 = self._commit_file(tree, "src/search.txt", "v1\n", "v1")
        uid = self.task("--branch", "feat-inc", "--level", "standard", title="增量祖先校验测试")["id"]

        ctx1 = self.call("context", "--task", uid, "--tree", tree)
        b1 = ctx1["review_target"]["binding_id"]
        self.assertNotIn("incremental_ranges", ctx1["review_target"])
        self.call("task", "advance", uid, "--rev", 1, "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:r1", "--review-of", b1)

        # 1. 同分支正常前移（sha1 是 sha2 的严格祖先）-> 输出两点增量导航 sha1..sha2
        sha2 = self._commit_file(tree, "src/search.txt", "v2\n", "v2")
        ctx2 = self.call("context", "--task", uid, "--tree", tree)
        rt2 = ctx2["review_target"]
        self.assertEqual(rt2["prev_commits"], {"backend": sha1})
        self.assertEqual(rt2["incremental_ranges"], {"backend": f"{sha1}..{sha2}"})
        self.assertIn("祖先", rt2["review_scope_hint"])

        # 盲审视图同步输出增量导航且绝不泄露历史 reviewer_id 或阻塞状态
        rctx2 = self.call("context", "--task", uid, "--view", "review", "--tree", tree)
        self.assertEqual(rctx2["review_target"]["incremental_ranges"], {"backend": f"{sha1}..{sha2}"})
        self.assertNotIn("blocked", rctx2["review_target"])
        self.assertNotIn("host:r1", json.dumps(rctx2, ensure_ascii=False))

        # 2. 模拟历史改写/分叉（amend 替代 sha1 后的提交，使 sha1 不再是 HEAD 祖先）-> 自动回退全量，不输出错误增量区间
        self.git(tree, "reset", "--hard", "HEAD~2")
        self._commit_file(tree, "src/search.txt", "rebased-v2\n", "rebased v2")
        ctx3 = self.call("context", "--task", uid, "--tree", tree)
        self.assertNotIn("incremental_ranges", ctx3["review_target"])
        self.assertNotIn("prev_commits", ctx3["review_target"])

    def test_waive_review_explicitly_waived_not_passed_and_forbidden_in_closed_loop(self):
        tree = self.gate_fixture()
        ref = self.case()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "测试方案", data={"body": "正文"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        uid = self.task("--branch", "demo", "--level", "standard", "--link", plan, "--link", ref)["id"]
        self.call("gate", "run", "backend", tree, "--task", uid)
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        bid = self.review_binding_id(uid)

        # 审员判 blocked（模拟存量误报）
        self.call("task", "advance", uid, "--rev", 2, "--review", "blocked",
                  "--reviewer", "host:false-pos", "--review-of", bid)
        self.assertIn("blocked_code_review", self.call("task", "check", uid, code=4)["gaps"])

        # 参数校验：缺 --decision / 与 --review 混用 / 不存在的 reviewer / 占用保留前缀 owner-waive: 均拒绝
        self.invoke("task", "advance", uid, "--rev", 3, "--waive-review", "host:false-pos",
                    "--review-of", bid, code=2, error="INVALID_INPUT")
        self.invoke("task", "advance", uid, "--rev", 3, "--waive-review", "host:false-pos",
                    "--review", "pass", "--reviewer", "host:x", "--review-of", bid,
                    "--decision", "混用", code=2, error="INVALID_INPUT")
        self.invoke("task", "advance", uid, "--rev", 3, "--waive-review", "host:nobody",
                    "--review-of", bid, "--decision", "不存在", code=2, error="INVALID_STATE")
        self.invoke("task", "advance", uid, "--rev", 3, "--review", "pass",
                    "--reviewer", "owner-waive:host:false-pos", "--review-of", bid,
                    code=2, error="INVALID_INPUT")

        # closed-loop 模式下严禁使用 --waive-review
        wf_path = self.home / "config/workflow.json"
        wf_path.write_text(json.dumps({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev"},
        }), encoding="utf-8")
        err_cl = self.invoke(
            "task", "advance", uid, "--rev", 3, "--waive-review", "host:false-pos",
            "--review-of", bid, "--decision", "自治尝试自放行", code=2, error="INVALID_STATE",
        )
        self.assertEqual(err_cl["error"]["details"]["reason"], "CLOSED_LOOP_WAIVE_FORBIDDEN")

        # 切回 supervised 模式，Owner 确认后使用 --waive-review 显式豁免：记为 waived=1，绝不冒充独立 passed
        wf_path.unlink()
        self.call(
            "task", "advance", uid, "--rev", 3, "--waive-review", "host:false-pos",
            "--review-of", bid, "--decision", "Owner 确认属 origin/master 存量误报，同意显式豁免放行",
        )
        chk = self.call("task", "check", uid)
        self.assertTrue(chk["ready"])
        self.assertEqual(chk["code_review"]["passed"], 0)
        self.assertEqual(chk["code_review"]["waived"], 1)
        self.assertEqual(chk["code_review"]["remaining"], 0)
        self.assertEqual(chk["code_review"]["blocked"], 0)

        # 双保险：切回 closed-loop 时不承认 waived 豁免、恢复返工计数，且允许独立审员用 --resolve-review 仲裁解除
        wf_path.write_text(json.dumps({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev"},
        }), encoding="utf-8")
        chk_cl = self.call("task", "check", uid, code=4)
        self.assertIn("blocked_code_review", chk_cl["gaps"])
        ctx_cl = self.call("context", "--task", uid)
        self.assertEqual(ctx_cl["review_target"]["rework_rounds"], 1)
        self.call(
            "task", "advance", uid, "--rev", 4, "--review", "pass",
            "--reviewer", "host:arbiter", "--review-of", bid,
            "--resolve-review", "host:false-pos", "--decision", "独立仲裁复核通过",
        )
        chk_cl_ok = self.call("task", "check", uid, code=4)
        self.assertNotIn("blocked_code_review", chk_cl_ok["gaps"])
        self.assertTrue(chk_cl_ok["code_review"]["ready"])
        self.assertEqual(chk_cl_ok["code_review"]["passed"], 1)
        self.assertEqual(chk_cl_ok["code_review"]["blocked"], 0)

        # 切回 supervised 正常结案
        wf_path.unlink()
        done = self.call("task", "complete", uid, "--rev", 5)
        self.assertEqual(done["status"], "done")

    def test_partial_waive_error_message_with_required_two(self):
        wf_path = self.home / "config/workflow.json"
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"guard_config": {"code_review": {"rounds": {"standard": 2}}}}},
        }), encoding="utf-8")
        tree = self.gate_fixture()
        ref = self.case()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "双审方案", data={"body": "正文"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        uid = self.task("--branch", "demo", "--level", "standard", "--link", plan, "--link", ref)["id"]
        self.call("gate", "run", "backend", tree, "--task", uid)
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        bid = self.review_binding_id(uid)
        self.call("task", "advance", uid, "--rev", 2, "--review", "blocked",
                  "--reviewer", "host:r1", "--review-of", bid)
        self.call("task", "advance", uid, "--rev", 3, "--waive-review", "host:r1",
                  "--review-of", bid, "--decision", "Owner 确认误报豁免")
        chk = self.call("task", "check", uid, code=4)
        self.assertEqual(chk["code_review"]["passed"], 0)
        self.assertEqual(chk["code_review"]["waived"], 1)
        self.assertEqual(chk["code_review"]["remaining"], 1)
        err_push = self.invoke("gate", "push", "backend", tree, "--task", uid, code=4, error="INCOMPLETE")
        self.assertIn("已独立通过 0 轮、显式豁免 1 轮（要求 2 轮），还需 1 位", err_push["error"]["message"])

    def test_single_repo_phased_task_can_link_multi_repo_plan_fb_db118a77fbb5(self):
        plan = self.call(
            "plan", "create", "--repo", "backend", "--repo", "admin",
            "--title", "双仓总方案", data={"body": "威胁边界与垂直切片"},
        )["id"]
        self.call("plan", "confirm", plan, "--rev", 1)

        # 单仓分期 Task（仅 backend）允许直接 --link 双仓总 Plan 并通过 confirmed_plan 校验
        tree = self.gate_fixture()
        ref = self.case()
        uid = self.task("--branch", "demo", "--level", "standard", "--link", plan, "--link", ref)["id"]
        self.call("gate", "run", "backend", tree, "--task", uid)
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        self.call("task", "advance", uid, "--rev", 2, *self.review_flags(uid))
        chk = self.call("task", "check", uid)
        self.assertTrue(chk["ready"])
        self.assertEqual(chk["gaps"], [])

        # 无关仓库的 Plan 仍被严格拒绝；部分重叠但互不包含（如 plan=[backend,admin] vs task=[backend,extra]）同样拒绝
        admin_only_plan = self.call(
            "plan", "create", "--repo", "admin", "--title", "纯 Admin 方案", data={"body": "正文"},
        )["id"]
        self.invoke(
            "task", "create", "--repo", "backend", "--title", "无关方案拦截",
            "--link", admin_only_plan, code=2, error="INVALID_INPUT",
        )
        from workflow.records import plan_repos_compatible
        self.assertTrue(plan_repos_compatible([], ["backend"]))
        self.assertTrue(plan_repos_compatible(["backend", "admin"], ["backend"]))
        self.assertTrue(plan_repos_compatible(["backend"], ["backend", "admin"]))
        self.assertFalse(plan_repos_compatible(["backend", "admin"], ["backend", "mobile"]))
        self.assertFalse(plan_repos_compatible(["backend"], []))

    def test_large_diff_and_bloated_plan_soft_warnings(self):
        # 1. 方案正文超 24KB 时给出非阻塞 warning
        big_body = "x" * 25000
        plan_res = self.invoke("plan", "create", "--repo", "backend", "--title", "偏胖方案", data={"body": big_body})
        self.assertTrue(plan_res["ok"])
        self.assertTrue(any("威胁边界" in w for w in plan_res["warnings"]), plan_res["warnings"])

        # 2. 首轮单仓待审文件 > 40 时给出非阻塞审查负担软告警；返工轮不重复告警
        tree = self.gate_fixture()
        for i in range(41):
            (Path(tree) / f"f_{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        self.git(tree, "add", ".")
        self.git(tree, "commit", "-qm", "41 files")
        uid = self.task("--branch", "demo", "--level", "standard", title="大 Diff 软告警测试")["id"]
        ctx1 = self.invoke("context", "--task", uid, "--tree", tree)
        self.assertTrue(ctx1["ok"])
        self.assertTrue(any("41 个文件" in w for w in ctx1["warnings"]), ctx1["warnings"])

        # 审查一次并提交同分支增量后（有 prev_commits），不再触发首轮大 Diff 告警
        b1 = ctx1["result"]["review_target"]["binding_id"]
        self.call("task", "advance", uid, "--rev", 1, "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:big1", "--review-of", b1)
        self._commit_file(tree, "f_0.txt", "updated\n", "small rework")
        ctx2 = self.invoke("context", "--task", uid, "--tree", tree)
        self.assertFalse(any("审查负担偏重" in w for w in ctx2["warnings"]), ctx2["warnings"])

    def test_rework_warning_silences_after_pass_and_task_advance_updates_title_body(self):
        tree = self.gate_fixture("backend", "feat-rework-clear")
        self._commit_file(tree, "a.txt", "v1\n", "v1")
        uid = self.task("--branch", "feat-rework-clear", "--level", "standard", title="旧标题 PR 1")["id"]

        # 触发 2/2 返工上限告警
        b1 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        r1 = self.call("task", "advance", uid, "--rev", 1, "--tree", tree,
                       "--review", "blocked", "--reviewer", "host:blk1", "--review-of", b1)
        self._commit_file(tree, "a.txt", "v2\n", "v2")
        b2 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        r2 = self.invoke("task", "advance", uid, "--rev", r1["rev"], "--tree", tree,
                         "--review", "blocked", "--reviewer", "host:blk2", "--review-of", b2)
        self.assertTrue(any("打回已达上限（2/2 轮）" in w for w in r2["warnings"]))

        # task advance --title --body 可同步范围演进且绝不清除当前 blocked 阻塞
        r_meta = self.call(
            "task", "advance", uid, "--rev", r2["result"]["rev"],
            "--title", "新标题全量 v13", "--body", "已更新为双仓全量 v13 说明",
        )
        self.assertEqual(r_meta["title"], "新标题全量 v13")
        shown = self.call("task", "show", uid)
        self.assertEqual(shown["body"], "已更新为双仓全量 v13 说明")
        self.assertIn("blocked_code_review", self.call("task", "check", uid, code=4)["gaps"])

        # 本轮 pass 过审后，开启新一轮主动迭代提交：保留累计 rework_rounds=2，但不再误刷“打回已达上限”告警
        self._commit_file(tree, "a.txt", "v3\n", "v3 pass")
        b3 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        r3 = self.call("task", "advance", uid, "--rev", r_meta["rev"], "--tree", tree,
                       "--review", "pass", "--reviewer", "host:pass3", "--review-of", b3)
        self._commit_file(tree, "a.txt", "v4\n", "v4 new iteration")
        ctx_new = self.invoke("context", "--task", uid, "--tree", tree)
        self.assertEqual(ctx_new["result"]["review_target"]["rework_rounds"], 2)
        self.assertFalse(any("打回已达上限" in w for w in ctx_new["warnings"]), ctx_new["warnings"])

        # 若新一轮迭代再次被打回，立刻恢复熔断告警（3/2）
        b4 = ctx_new["result"]["review_target"]["binding_id"]
        r4 = self.invoke("task", "advance", uid, "--rev", r3["rev"], "--tree", tree,
                         "--review", "blocked", "--reviewer", "host:blk4", "--review-of", b4)
        self.assertTrue(any("打回已达上限（3/2 轮）" in w for w in r4["warnings"]), r4["warnings"])

    def test_cross_repo_tree_placeholder_hints_match_cli_syntax(self):
        # 跨仓任务在 next_actions 与 review_target_hint 中直接输出 --tree ALIAS=<...> 模板
        uid_cross = self.call(
            "task", "create", "--repo", "backend", "--repo", "admin",
            "--title", "跨仓提示测试", "--acceptance", "双仓通过",
        )["id"]
        ctx_cross = self.call("context", "--task", uid_cross)
        self.assertIn("--tree backend=<PATH> --tree admin=<PATH>", ctx_cross["review_target_hint"])
        chk_cross = self.call("task", "check", uid_cross, code=4)
        cr_actions = [a["cmd"] for a in chk_cross["next_actions"] if a["action"] == "code_review"]
        self.assertTrue(any("--tree backend=<worktree> --tree admin=<worktree>" in c for c in cr_actions), cr_actions)

        # 单仓任务保持简洁 --tree <PATH> / --tree <worktree>
        uid_single = self.task("--branch", "demo", "--level", "standard", title="单仓提示测试")["id"]
        ctx_single = self.call("context", "--task", uid_single)
        self.assertIn("--tree <PATH>", ctx_single["review_target_hint"])
        chk_single = self.call("task", "check", uid_single, code=4)
        cr_single = [a["cmd"] for a in chk_single["next_actions"] if a["action"] == "code_review"]
        self.assertTrue(any("--tree <worktree>" in c for c in cr_single), cr_single)


if __name__ == "__main__":
    unittest.main()
