"""分级交付的公开 CLI 契约，在临时 Git 仓中跑真实门禁。"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_workflow_cli import CLI, SAMPLE, RULE


class TaskLevels(CLI):
    def create(self, *args, title="调整提示文字"):
        return self.call("task", "create", "--repo", "backend", "--title", title, *args)

    def commit(self, tree, name):
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("example")
        self.git(tree, "add", name)
        self.git(tree, "commit", "-qm", "change")

    def test_light_gate_review_and_completion_without_suite(self):
        tree = self.gate_fixture()
        self.commit(tree, "docs/readme.md")
        task = self.create("--branch", "demo")
        uid = task["id"]
        self.assertEqual(task["level"], "light")
        first = self.call("task", "check", uid, code=4)
        self.assertIn("backend:missing_gate", first["gaps"])
        run = self.call("gate", "run", "backend", tree)
        summary = self.call("verify", "show", run["verify"])
        self.assertEqual((summary["source"], summary["task"], summary["passed"]), ("gate", uid, {"unit": 3}))
        self.assertNotIn(str(tree), json.dumps(summary, ensure_ascii=False))
        current = self.call("task", "context", uid)
        self.assertEqual(current["task"]["candidate"], self.git(tree, "rev-parse", "HEAD"))
        self.assertEqual(current["check"]["gaps"], [])
        self.assertTrue(current["check"]["ready"])
        self.call("gate", "push", "backend", tree, "--dry-run", "--task", uid)
        args = ("task", "complete", uid, "--rev", 2, "--key", "done")
        self.assertEqual(self.call(*args)["status"], "done")
        self.assertTrue(self.call(*args)["replayed"])
        done_ctx = self.call("context", "--task", uid)
        self.assertNotIn("review_target", done_ctx)
        self.assertNotIn("review_target_hint", done_ctx)

    def test_stale_and_failed_rerun_block_completion(self):
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.commit(tree, "change")
        self.call("task", "complete", uid, "--rev", 2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        (tree / "dirty").write_text("unfinished")
        self.call("gate", "run", "backend", tree, code=4)
        (tree / "dirty").unlink()
        self.call("task", "complete", uid, "--rev", self.call("task", "show", uid)["rev"], code=4)

    def test_risk_paths_promote_even_on_failure_and_cannot_be_hidden(self):
        tree = self.gate_fixture()
        uid = self.create("--level", "light", "--branch", "demo")["id"]
        for name in ("src/main/java/example/order/Pay.java", "schema.proto", "upgrade.sql"):
            self.commit(tree, name)
        (tree / "dirty").write_text("x")
        args = ("gate", "run", "backend", tree)
        self.call(*args, "--task", uid, "--dry-run")
        self.assertEqual(self.call("task", "show", uid)["level"], "light")
        self.call(*args, code=4)
        promoted = self.call("task", "show", uid)
        self.assertEqual(promoted["level"], "standard")
        self.assertEqual(promoted["risk_factors"], ["critical_business", "database", "public_api"])
        self.call("task", "advance", uid, "--rev", 2, "--level", "light", "--reason", "只是小改动",
                  code=2, error="INVALID_STATE")
        (tree / "dirty").unlink()
        self.git(tree, "rm", "-qr", "src", "schema.proto", "upgrade.sql")
        self.git(tree, "commit", "-qm", "revert")
        self.call(*args, *self.review_flags(uid, tree))
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["level"], "standard")
        self.assertCountEqual(check["gaps"], ["missing_acceptance", "missing_confirmed_plan", "missing_cases"])

    def test_standard_needs_confirmed_plan_pinned_evidence_and_review(self):
        self.enable_human_signoff()
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "方案", data={"body": "业务验收"})["id"]
        ref = self.case()
        uid = self.task("--risk", "performance", "--link", plan, "--link", ref, "--branch", "demo")["id"]
        # 方案未确认前，门禁与核验均硬拦防抢跑
        err_gate = self.invoke("gate", "run", "backend", tree, *self.review_flags(uid, tree), code=4, error="INCOMPLETE")
        self.assertEqual(err_gate["error"]["reason"], "PLAN_UNCONFIRMED")
        draft_gaps = self.call("task", "check", uid, code=4)["gaps"]
        self.assertIn(plan + ":unconfirmed_plan", draft_gaps)
        self.assertIn(f"plan:{plan}:plan_unconfirmed", draft_gaps)
        # 确认方案后自动解锁门禁、证据登记与人工签收闭环
        self.call("plan", "confirm", plan, "--rev", 1)
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        self.assertIn(ref + ":missing_evidence", self.call("task", "check", uid, code=4)["gaps"])
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["gaps"], [ref + ":needs_confirmation"])
        review = self.home / "config/reviews" / (uid + ".json")
        review.parent.mkdir()
        review.write_text(json.dumps({"digest": check["review_digest"]}))
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        new = self.call("task", "check", uid, code=4)
        self.assertNotEqual(check["review_digest"], new["review_digest"])
        review.write_text(json.dumps({"digest": new["review_digest"]}))
        self.assertEqual(self.call("task", "complete", uid, "--rev", 4)["status"], "done")

    def test_cross_repo_has_distinct_branches_and_receipts(self):
        api = self.gate_fixture()
        ui = self.gate_fixture("admin", "ui")
        task = self.create("--repo", "admin", "--level", "light")
        self.assertEqual((task["level"], task["risk_factors"]), ("standard", ["cross_repo"]))
        uid = task["id"]
        self.env["WF_TASK"] = uid
        self.call("gate", "run", "backend", api, *self.review_flags(uid, f"backend={api}", f"admin={ui}"),
                  code=2, error="INVALID_INPUT")
        self.call("gate", "run", "backend", api)
        self.assertIn("admin:missing_gate", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "run", "admin", ui, *self.review_flags(uid, f"backend={api}", f"admin={ui}"))
        doc = self.call("task", "show", uid)
        self.assertEqual(doc["branches"], {"backend": "demo", "admin": "ui"})
        self.assertEqual(set(doc["commits"]), {"backend", "admin"})
        # V3：代码审查绑定各仓提交、基线与范围，不再绑定易变的 Gate Verify ID。
        self.assertEqual(doc["commits"], doc["code_review"]["commits"])
        self.assertEqual(doc["baselines"], doc["code_review"]["baselines"])
        self.call("task", "resolve", "--repo", "backend", "--branch", "ui", code=2, error="NOT_FOUND")
        self.assertEqual(self.call("task", "resolve", "--repo", "admin", "--commit", doc["commits"]["admin"])["id"], uid)
        check = self.call("task", "check", uid, code=4)
        self.assertNotIn("missing_code_review", check["gaps"])
        self.assertNotIn("missing_confirmed_plan", check["gaps"])
        self.assertNotIn("confirmed_plan", check["requirements"])

    def test_v3_review_before_gate_same_sha_rerun_and_invalidation(self):
        self.enable_human_signoff()
        api = self.gate_fixture()
        ui = self.gate_fixture("admin", "ui")
        cid = self.call("case", "create", "--repo", "backend", "--repo", "admin", "--title", "跨仓协议兼容",
                        data={"body": "前后端联合验证", "rules": RULE})["id"]
        self.call("case", "publish", cid, "--rev", 1)
        ref = cid + "@1"
        # 普通跨仓免 Plan，先通过 --tree 登记审查，再跑 Gate（不重传 --review）
        task = self.call("task", "create", "--repo", "backend", "--repo", "admin", "--title", "跨仓可选字段",
                         "--acceptance", "前后端兼容新增可选字段", "--link", ref)
        uid = task["id"]
        self.assertEqual(task["level"], "standard")
        ctx0 = self.call("task", "context", uid)
        self.assertEqual(ctx0["check"]["requirements"], ["gate", "code_review", "acceptance", "case", "verify", "review_digest", "cross_repo_case"])
        self.assertFalse(ctx0["check"]["reasons"]["plan_required"])
        # 先审后测
        reviewed = self.call("task", "advance", uid, "--rev", 1,
                             *self.review_flags(uid, f"backend={api}", f"admin={ui}"),
                             "--tree", f"backend={api}", "--tree", f"admin={ui}")
        self.assertEqual(reviewed["code_review"]["reviews"][0]["verdict"], "pass")
        self.assertEqual(reviewed["branches"], {"backend": "demo", "admin": "ui"})
        # 并发写冲突必须以最新修订号重读，不能覆盖
        self.call("task", "advance", uid, "--rev", 1, "--decision", "stale", code=3, error="CONFLICT")
        # 依次跑两仓 Gate（不传 --review），已有审查应保留
        self.call("gate", "run", "backend", api, "--task", uid)
        self.call("gate", "run", "admin", ui, "--task", uid)
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["gaps"], [ref + ":needs_confirmation"])
        review_file = self.home / "config/reviews" / (uid + ".json")
        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text(json.dumps({"digest": check["review_digest"]}))
        self.assertTrue(self.call("task", "check", uid)["ready"])
        # 同 SHA 重跑 Gate（不传 --review）：审查保留，但旧人工签收不自动复用
        self.call("gate", "run", "backend", api, "--task", uid)
        rerun = self.call("task", "check", uid, code=4)
        self.assertEqual(rerun["gaps"], [ref + ":needs_confirmation"])
        self.assertNotIn("missing_code_review", rerun["gaps"])
        self.assertNotEqual(rerun["review_digest"], check["review_digest"])
        # 同 SHA 重跑失败仍阻塞交付
        (api / "dirty").write_text("broken")
        self.call("gate", "run", "backend", api, "--task", uid, code=4)
        (api / "dirty").unlink()
        self.assertIn("backend:stale_gate", self.call("task", "check", uid, code=4)["gaps"])
        # 单仓换 SHA 后旧审查失效
        self.commit(ui, "ui-change.txt")
        self.call("gate", "run", "admin", ui, "--task", uid)
        self.assertIn("missing_code_review", self.call("task", "check", uid, code=4)["gaps"])
        # 跨仓叠加鉴权风险后必须有已确认 Plan
        self.call("task", "advance", uid, "--rev", self.call("task", "show", uid)["rev"], "--risk", "auth")
        auth_check = self.call("task", "check", uid, code=4)
        self.assertIn("confirmed_plan", auth_check["requirements"])
        self.assertIn("missing_confirmed_plan", auth_check["gaps"])

    def test_branch_resolution_and_worktree_binding(self):
        tree = self.gate_fixture()
        args = ("gate", "run", "backend", tree)
        self.call(*args, code=2, error="TASK_REQUIRED")
        uid = self.create()["id"]
        self.call("worktree", "add", "backend", "feature", "--task", uid)
        self.assertEqual(self.call("task", "resolve", "--branch", "feature")["id"], uid)
        self.call(*args, "--task", uid, code=3, error="CONFLICT")
        selected = self.create("--branch", "demo", title="事项一")["id"]
        self.create("--branch", "demo", title="事项二")
        self.call(*args, code=2, error="AMBIGUOUS")
        self.assertEqual(self.call(*args, "--task", selected)["task"]["id"], selected)

    def test_manual_level_and_production(self):
        task = self.create("--level", "standard")
        args = ("task", "advance", task["id"], "--rev", 1, "--level", "light")
        self.call(*args, code=2, error="INVALID_INPUT")
        light = self.call(*args, "--reason", "仅改提示文案")
        self.assertIn("仅改提示文案", light["decisions"][-1])
        promoted = self.call("task", "advance", task["id"], "--rev", 2, "--risk", "auth")
        self.assertEqual(promoted["level"], "standard")
        prod = self.create("--env", "prod", "--level", "light", title="上线后观察")
        self.assertEqual(prod["risk_factors"], [])
        self.assertEqual(prod["level"], "light")
        obs_prod = self.call("task", "advance", prod["id"], "--rev", 1, "--stage", "observing")
        self.assertEqual(obs_prod["risk_factors"], ["production_observation"])
        self.assertEqual(obs_prod["level"], "standard")
        review = self.task("--repo", "admin", kind="review", title="跨仓审查")
        info = self.call("task", "check", review["id"], code=4)
        self.assertEqual(info["gaps"], ["missing_conclusion"])

    def test_invalid_risk_policy_fails_doctor(self):
        config = self.home / "config/work.json"
        data = json.loads(config.read_text())
        data["risk_paths"]["backend"]["auth"] = ["../unsafe"]
        config.write_text(json.dumps(data))
        self.call("doctor", code=2, error="INVALID_DATA")


    def test_negative_review_and_extra_failure_block_light(self):
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo")["id"]
        ref = self.case()
        args = ("gate", "run", "backend", tree, "--review")
        self.call(*args, "有阻塞", code=2, error="INVALID_INPUT")
        bid = self.review_binding_id(uid, tree)
        self.call("gate", "run", "backend", tree, "--review", "blocked", "--reviewer", "host:rev-a", "--review-of", bid)
        self.assertIn("blocked_code_review", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "push", "backend", tree, "--task", uid, "--dry-run", code=4)
        # 普通 pass 不能反向覆盖阻塞，须由新独立审查者使用 --resolve-review 复核
        self.call("task", "advance", uid, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:rev-a", "--review-of", bid, code=2, error="INVALID_STATE")
        self.call("task", "advance", uid, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:rev-b", "--review-of", bid,
                  "--resolve-review", "host:rev-a", "--decision", "确认该阻塞为误报")
        record = ("verify", "record", "--task", uid, "--case", ref)
        self.call(*record, data={"samples": {ref: dict(SAMPLE, errors=30)}}, code=4)
        self.assertIn(ref + ":fail", self.call("task", "check", uid, code=4)["gaps"])
        self.call("task", "complete", uid, "--rev", 3, code=4)
        self.call(*record, data={"samples": {ref: SAMPLE}})
        self.assertTrue(self.call("task", "check", uid)["ready"])
        preview = self.invoke("task", "complete", uid, "--rev", 3, "--dry-run")
        self.assertTrue(preview["warnings"])
        self.assertEqual(self.call("task", "show", uid)["status"], "active")
        self.assertEqual(self.call("task", "complete", uid, "--rev", 3)["status"], "done")

    def test_production_requires_observation_window(self):
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo", "--risk", "production_observation")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))
        gaps = self.call("task", "check", uid, code=4)["gaps"]
        self.assertIn("not_observing_production", gaps)
        self.assertIn("missing_production_window", gaps)
        ref = self.case(hours=24)
        self.call("task", "advance", uid, "--rev", 2, "--stage", "observing", "--env", "prod",
                  "--case", ref, "--acceptance", "上线后连续 24 小时超时率低于 2%")
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}}, code=4)
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["level"], "standard")
        self.assertIn("production_window", check["requirements"])
        self.assertCountEqual(check["gaps"], ["missing_confirmed_plan", "missing_deployment", "missing_code_review", ref + ":unknown"])


    def test_upgrading_does_not_release_block_or_prevent_correction(self):
        uid = self.task(kind="review")["id"]
        self.call("task", "advance", uid, "--rev", 1, "--conclusion", "已复核")
        args = ("verify", "record", "--task", uid, "--candidate", "v1")
        blocked = self.call(*args, data={"summary": "blocked"}, code=4)
        task = self.call("task", "advance", uid, "--rev", 2, "--level", "standard")
        self.assertEqual(task["acceptance_rev"], blocked["acceptance_rev"])
        self.assertIn("blocked_run", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*args, "--supersedes", blocked["id"], data={"summary": "review"}, code=4)
        self.assertTrue(self.call("task", "check", uid)["ready"])

    def test_v3_production_observation_decoupled_from_worktree_and_obs_matrix(self):
        self.enable_human_signoff()
        import shutil
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "生产超时观察方案",
                         data={"body": "PR #101 发布后 24h 观察"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)

        def prod_case(metric, **extra):
            rule = dict(metric=metric, snapshot="scope-prod-v1", min_samples=100, hours=24, require_peak=True, **extra)
            c = self.call("case", "create", "--repo", "backend", "--title", metric,
                          data={"body": "24h 生产观察", "rules": rule})["id"]
            self.call("case", "publish", c, "--rev", 1)
            return c + "@1"

        sso = prod_case("search_sso_timeout", max_rate=0.02)
        nbb = prod_case("search_nbb_timeout", max_rate=0.02)
        brk = prod_case("scope_breaker", max_errors=0)

        # 未完成门禁时禁止直接固定部署依据
        unverified = self.create("--branch", "demo", "--risk", "production_observation", "--env", "prod",
                                 "--acceptance", "连续 24h 达标", "--link", plan, "--link", sso)["id"]
        self.call("task", "advance", unverified, "--rev", 1, "--stage", "observing",
                  "--deployed-at", "2026-01-01T00:00:00Z", "--deploy-source", "PR#101", code=4)

        # 场景 A：缺少交付部署依据时删工作树 → 仍被 stale_gate 阻塞
        no_dep_tree = self.gate_fixture("admin", "obs-nodep")
        no_dep = self.call("task", "create", "--repo", "admin", "--title", "无部署凭据观察",
                           "--branch", "obs-nodep", "--risk", "production_observation")["id"]
        self.call("gate", "run", "admin", no_dep_tree, *self.review_flags(no_dep, no_dep_tree))
        self.call("task", "advance", no_dep, "--rev", 2, "--stage", "observing", "--env", "prod",
                  "--acceptance", "观察 24h")
        shutil.rmtree(no_dep_tree)
        self.assertIn("admin:stale_gate", self.call("task", "check", no_dep, code=4)["gaps"])

        # 场景 B：完成门禁与审查 → 固定部署依据（合并 SHA 异于受测 SHA 须说明）→ 删工作树与本地门禁目录
        uid = self.call("task", "create", "--repo", "backend", "--title", "生产超时 24h 观察",
                        "--branch", "demo", "--risk", "production_observation",
                        "--acceptance", "发布后连续 24h 超时率<2% 且熔断为 0",
                        "--link", plan, "--link", sso, "--link", nbb, "--link", brk)["id"]
        self.call("gate", "run", "backend", tree, "--task", uid, *self.review_flags(uid, tree))
        merge_sha = "1111111111111111111111111111111111111111"
        dep1 = "2026-01-01T00:00:00Z"
        win_end = "2026-01-02T00:00:00Z"
        # 合并 SHA 不同但未传 --deploy-note 应拒绝
        self.call("task", "advance", uid, "--rev", 2, "--stage", "observing", "--env", "prod",
                  "--deployed-at", dep1, "--deploy-version", merge_sha, "--deploy-source", "PR#101",
                  code=2, error="INVALID_INPUT")
        obs = self.call("task", "advance", uid, "--rev", 2, "--stage", "observing", "--env", "prod",
                        "--deployed-at", dep1, "--deploy-version", merge_sha, "--deploy-source", "PR#101",
                        "--deploy-note", "squash merge to master")
        self.assertEqual(obs["candidate"], merge_sha)
        self.assertEqual(obs["deployment"]["source"], "PR#101")
        # 删除原开发工作树及 .local/test-gates，生产观察不得报 stale_gate
        shutil.rmtree(tree)
        shutil.rmtree(self.root / ".local/test-gates", ignore_errors=True)
        after_rm = self.call("task", "check", uid, code=4)
        self.assertNotIn("backend:stale_gate", after_rm["gaps"])
        self.assertNotIn("missing_code_review", after_rm["gaps"])

        def sample(errors=5, total=1000, deployed=dep1, start=dep1, end=win_end, peak=True, cov=True):
            data = {"snapshot": "scope-prod-v1", "coverage": cov, "peak_coverage": peak,
                    "deployed": deployed, "from": start, "to": end}
            if total is not None:
                data["total"] = total
            if errors is not None:
                data["errors"] = errors
            return data

        rec = ("verify", "record", "--task", uid)
        # 刚好 2% → fail；分母缺失 / 样本不足 / 高峰覆盖不足 → unknown
        self.call(*rec, "--case", sso, data={"samples": {sso: sample(errors=20, total=1000)}}, code=4)
        self.assertIn(sso + ":fail", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*rec, "--case", sso, data={"samples": {sso: sample(total=None)}}, code=4)
        self.assertIn(sso + ":unknown", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*rec, "--case", sso, data={"samples": {sso: sample(total=50, errors=0)}}, code=4)
        self.assertIn(sso + ":unknown", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*rec, "--case", sso, data={"samples": {sso: sample(errors=2, peak=False)}}, code=4)
        self.assertIn(sso + ":unknown", self.call("task", "check", uid, code=4)["gaps"])

        # 三项不同部署时间 → inconsistent_deployment & deployment_mismatch
        dep_other = "2026-01-01T01:00:00Z"
        end_other = "2026-01-02T01:00:00Z"
        self.call(*rec, "--case", sso, data={"samples": {sso: sample(errors=5)}})
        self.call(*rec, "--case", nbb, data={"samples": {nbb: sample(errors=5, deployed=dep_other, start=dep_other, end=end_other)}})
        self.call(*rec, "--case", brk, data={"samples": {brk: sample(errors=0)}})
        mismatch = self.call("task", "check", uid, code=4)["gaps"]
        self.assertIn("inconsistent_deployment", mismatch)
        self.assertIn("deployment_mismatch", mismatch)

        # 同一部署但不同观察窗口 → inconsistent_window
        self.call(*rec, "--case", nbb, data={"samples": {nbb: sample(errors=5, end="2026-01-02T02:00:00Z")}})
        self.assertIn("inconsistent_window", self.call("task", "check", uid, code=4)["gaps"])

        # 同一部署、同一 24h 窗口、全部达标 → 进入最终人工确认
        self.call(*rec, "--case", nbb, data={"samples": {nbb: sample(errors=5)}})
        ready_for_sign = self.call("task", "check", uid, code=4)
        self.assertCountEqual(ready_for_sign["gaps"],
                              [sso + ":needs_confirmation", nbb + ":needs_confirmation", brk + ":needs_confirmation"])

        # 观察期间重新发布 → acceptance_rev 递增，旧观察证据全部失效，需按新部署重新观察
        dep2 = "2026-01-03T00:00:00Z"
        end2 = "2026-01-04T00:00:00Z"
        self.call("task", "advance", uid, "--rev", obs["rev"], "--deployed-at", dep2,
                  "--deploy-version", merge_sha, "--deploy-source", "PR#101-redeploy",
                  "--deploy-note", "redeploy same merge")
        redeploy_check = self.call("task", "check", uid, code=4)
        self.assertIn(sso + ":missing_evidence", redeploy_check["gaps"])
        self.call(*rec, "--case", sso, "--case", nbb, "--case", brk,
                  data={"samples": {sso: sample(errors=3, deployed=dep2, start=dep2, end=end2),
                                    nbb: sample(errors=4, deployed=dep2, start=dep2, end=end2),
                                    brk: sample(errors=0, deployed=dep2, start=dep2, end=end2)}})
        final_check = self.call("task", "check", uid, code=4)
        self.assertTrue(final_check["review_digest"])
        review_file = self.home / "config/reviews" / (uid + ".json")
        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text(json.dumps({"digest": final_check["review_digest"]}))
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.assertEqual(self.call("task", "complete", uid, "--rev", self.call("task", "show", uid)["rev"])["status"], "done")

    def test_gate_base_forward_compatible_and_rejects_rewrite_or_drift(self):
        tree = self.gate_fixture()
        main_tree = self.root / "main backend"
        self.git(tree, "worktree", "add", "-q", main_tree, "main")
        self.commit(tree, "feature.txt")
        uid = self.create("--branch", "demo")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(uid, tree))

        # 1. 默认分支合入无关提交（merge-base 不变）→ gate check / task check 通过
        self.commit(main_tree, "unrelated.txt")
        self.git(main_tree, "push", "-q", "origin", "main")
        self.git(tree, "fetch", "-q", "origin", "main")
        self.call("gate", "check", "backend", tree, "--task", uid)
        self.assertTrue(self.call("task", "check", uid)["ready"])

        # 2. 受测提交已合并入默认分支（sha 为默认分支祖先）→ gate check / task check / task complete 通过
        self.git(main_tree, "merge", "--no-ff", "-qm", "merge demo", "demo")
        self.git(main_tree, "push", "-q", "origin", "main")
        self.git(tree, "fetch", "-q", "origin", "main")
        self.call("gate", "check", "backend", tree, "--task", uid)
        self.assertTrue(self.call("task", "check", uid)["ready"])
        rev = self.call("task", "show", uid)["rev"]
        self.assertEqual(self.call("task", "complete", uid, "--rev", rev)["status"], "done")

        # 3. 默认分支被强推改写历史（recorded_base 不再是默认分支祖先）→ gate check 拒绝并报 stale_gate
        uid2 = self.create("--branch", "demo", title="改写基线测试")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(uid2, tree))
        self.git(main_tree, "reset", "--hard", "HEAD~1")
        self.git(main_tree, "commit", "--amend", "--allow-empty", "-qm", "rewritten base")
        self.git(main_tree, "push", "-qf", "origin", "main")
        self.git(tree, "fetch", "-q", "origin", "main")
        self.call("gate", "check", "backend", tree, "--task", uid2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid2, code=4)["gaps"])

        # 4. 分支提交 sha 变化 → 仍报 stale_gate
        self.call("gate", "run", "backend", tree, *self.review_flags(uid2, tree))
        self.commit(tree, "extra.txt")
        self.call("gate", "check", "backend", tree, "--task", uid2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid2, code=4)["gaps"])

    def _set_work_rounds(self, **rounds):
        wf_file = self.home / "config/workflow.json"
        if not rounds:
            wf_file.unlink(missing_ok=True)
            return
        rounds.setdefault("light", 1)
        wf_file.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"guard_config": {"code_review": {"rounds": rounds}}}},
        }), encoding="utf-8")

    def test_multi_round_code_review_r01_to_r07_g01_g02_matrix(self):
        # 在隔离 Work 覆写 standard=2，完整验证 R01-R07、G01-G02
        self._set_work_rounds(standard=2)
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "多轮审查方案", data={"body": "方案"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        ref = self.case()
        uid = self.task("--risk", "performance", "--link", plan, "--link", ref, "--branch", "demo")["id"]

        # 无完整快照时不提供伪造 binding_id，给出 review_target_hint
        ctx_empty = self.call("context", "--task", uid)
        self.assertNotIn("review_target", ctx_empty)
        self.assertIn("--tree", ctx_empty["review_target_hint"])

        # G01: 三个入口仅传裸 --review pass / 缺 --reviewer / 缺 --review-of / 孤立参数均报 INVALID_INPUT
        for bad in (
            ("task", "advance", uid, "--rev", 1, "--review", "pass", "--tree", tree),
            ("task", "advance", uid, "--rev", 1, "--review", "pass", "--reviewer", "host:a", "--tree", tree),
            ("task", "advance", uid, "--rev", 1, "--reviewer", "host:a"),
            ("task", "advance", uid, "--rev", 1, "--review-of", "abc"),
            ("task", "complete", uid, "--rev", 1, "--review", "pass"),
            ("gate", "run", "backend", tree, "--review", "pass"),
            ("gate", "run", "backend", tree, "--reviewer", "host:a"),
        ):
            self.call(*bad, code=2, error="INVALID_INPUT")

        # 跑通门禁（不带 --review），验证 context --task 和 task context 返回一致的 review_target (required=2)
        self.call("gate", "run", "backend", tree)
        ctx1 = self.call("context", "--task", uid)
        tctx1 = self.call("task", "context", uid)
        self.assertEqual(ctx1["review_target"], tctx1["review_target"])
        bid1 = ctx1["review_target"]["binding_id"]
        self.assertEqual(ctx1["review_target"]["required"], 2)
        self.assertEqual(ctx1["check"]["code_review"],
                         {"required": 2, "passed": 0, "remaining": 2, "blocked": 0, "ready": False, "binding_id": bid1})

        # R07: --dry-run 不落盘、不增加轮数
        rev = self.call("task", "show", uid)["rev"]
        self.call("task", "advance", uid, "--rev", rev, "--review", "pass",
                  "--reviewer", "host:sess-a", "--review-of", bid1, "--dry-run")
        self.assertEqual(self.call("task", "check", uid, code=4)["code_review"]["passed"], 0)

        # R01 + R02 + R07 + G02: 第 1 位独立审查者 A 通过 -> 1/2；重放/同 ID 重试 unchanged 且不涨 rev；gate push & complete 均被拦
        first = self.call("task", "advance", uid, "--rev", rev, "--key", "rev-a-1",
                          "--review", "pass", "--reviewer", "host:sess-a", "--review-of", bid1)
        self.assertTrue(self.call("task", "advance", uid, "--rev", rev, "--key", "rev-a-1",
                                  "--review", "pass", "--reviewer", "host:sess-a", "--review-of", bid1)["replayed"])
        # 同 rev 并发写入第 2 位审查者 -> CONFLICT，不丢 A 的结论
        self.call("task", "advance", uid, "--rev", rev, "--review", "pass",
                  "--reviewer", "host:sess-b", "--review-of", bid1, code=3, error="CONFLICT")
        # 同 ID 同结论重试 -> unchanged=True，rev 不递增
        dup_a = self.call("task", "advance", uid, "--rev", first["rev"], "--review", "pass",
                          "--reviewer", "host:sess-a", "--review-of", bid1)
        self.assertTrue(dup_a.get("unchanged"))
        self.assertEqual(self.call("task", "show", uid)["rev"], first["rev"])
        chk_1of2 = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_1of2["code_review"],
                         {"required": 2, "passed": 1, "remaining": 1, "blocked": 0, "ready": False, "binding_id": bid1})
        self.assertIn("missing_code_review", chk_1of2["gaps"])
        # G02: 1/2 时 gate push 被拦截并给出 1/2 进度（不调用外部 push）
        push_err = self.invoke("gate", "push", "backend", tree, "--task", uid, code=4, error="INCOMPLETE")
        self.assertIn("1/2", push_err["error"]["message"])
        self.assertEqual(push_err["error"]["code_review"]["remaining"], 1)
        # 1/2 时 task complete 被拦截
        self.call("task", "complete", uid, "--rev", first["rev"], code=4)

        # R02 + R03: B 阻塞 -> 优先 blocked_code_review；C 普通 pass 无法消除阻塞；A 不能兼任复核者；C 用新独立会话 --resolve-review 解除
        rev_b = self.call("task", "advance", uid, "--rev", first["rev"], "--review", "blocked",
                          "--reviewer", "host:sess-b", "--review-of", bid1,
                          "--decision", "超时后缺少幂等保护")
        chk_blk = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_blk["code_review"],
                         {"required": 2, "passed": 1, "remaining": 1, "blocked": 1, "ready": False, "binding_id": bid1})
        self.assertIn("blocked_code_review", chk_blk["gaps"])
        # 普通 pass（D）不消除 B 的阻塞，哪怕 passed=2 & remaining=0 仍不可放行
        rev_d = self.call("task", "advance", uid, "--rev", rev_b["rev"], "--review", "pass",
                          "--reviewer", "host:sess-d", "--review-of", bid1)
        chk_still_blk = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_still_blk["code_review"],
                         {"required": 2, "passed": 2, "remaining": 0, "blocked": 1, "ready": False, "binding_id": bid1})
        self.assertIn("blocked_code_review", chk_still_blk["gaps"])
        # A 已通过，不能兼任复核者；缺 --decision 或无效目标也被拒
        self.call("task", "advance", uid, "--rev", rev_d["rev"], "--review", "pass",
                  "--reviewer", "host:sess-a", "--review-of", bid1,
                  "--resolve-review", "host:sess-b", "--decision", "自兼", code=3, error="CONFLICT")
        self.call("task", "advance", uid, "--rev", rev_d["rev"], "--review", "pass",
                  "--reviewer", "host:sess-c", "--review-of", bid1,
                  "--resolve-review", "host:sess-b", code=2, error="INVALID_INPUT")
        self.call("task", "advance", uid, "--rev", rev_d["rev"], "--review", "pass",
                  "--reviewer", "host:sess-c", "--review-of", bid1,
                  "--resolve-review", "host:nobody", "--decision", "不存在", code=2, error="INVALID_STATE")
        # C 以新独立会话显式复核 B 的误报 -> blocked 归零，code_review.ready=True，但仍遵守 case/verify 门禁 (G02)
        rev_c = self.call("task", "advance", uid, "--rev", rev_d["rev"], "--review", "pass",
                          "--reviewer", "host:sess-c", "--review-of", bid1,
                          "--resolve-review", "host:sess-b", "--decision", "已核实上游具备幂等键，属误报")
        chk_2of2 = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_2of2["code_review"],
                         {"required": 2, "passed": 3, "remaining": 0, "blocked": 0, "ready": True, "binding_id": bid1})
        self.assertNotIn("missing_code_review", chk_2of2["gaps"])
        self.assertNotIn("blocked_code_review", chk_2of2["gaps"])
        self.assertIn(ref + ":missing_evidence", chk_2of2["gaps"])
        # C 撤回通过改为 blocked -> B 的解除失效且 C 也阻塞（blocked=2）
        rev_c_blk = self.call("task", "advance", uid, "--rev", rev_c["rev"], "--review", "blocked",
                              "--reviewer", "host:sess-c", "--review-of", bid1)
        chk_reblk = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_reblk["code_review"]["blocked"], 2)
        self.assertIn("blocked_code_review", chk_reblk["gaps"])

        # R04: 审查派发后 HEAD 推进（Task --rev 未变）-> 旧 binding_id 登记冲突，不覆盖、不误记
        self.commit(tree, "fix-idempotency.txt")
        self.call("task", "advance", uid, "--rev", rev_c_blk["rev"], "--tree", tree,
                  "--review", "pass", "--reviewer", "host:sess-e", "--review-of", bid1, code=3, error="CONFLICT")
        # 用 context --task --tree 取新版本 binding_id，两轮独立审查通过后（先审后测）门禁追上
        ctx_new = self.call("context", "--task", uid, "--tree", tree)
        bid2 = ctx_new["review_target"]["binding_id"]
        self.assertNotEqual(bid1, bid2)
        r_e = self.call("task", "advance", uid, "--rev", rev_c_blk["rev"], "--tree", tree,
                        "--review", "pass", "--reviewer", "host:sess-e", "--review-of", bid2)
        r_f = self.call("task", "advance", uid, "--rev", r_e["rev"], "--tree", tree,
                        "--review", "pass", "--reviewer", "host:sess-f", "--review-of", bid2)
        # 此时测试仍是旧提交，新审查尚未与门禁版本一致，不可放行
        chk_mismatch = self.call("task", "check", uid, code=4)
        self.assertIn("backend:stale_gate", chk_mismatch["gaps"])
        self.assertIn("missing_code_review", chk_mismatch["gaps"])
        # 重跑门禁追上新提交 -> 新审查立即生效 (2/2 ready)
        self.call("gate", "run", "backend", tree)
        chk_synced = self.call("task", "check", uid, code=4)
        self.assertTrue(chk_synced["code_review"]["ready"])
        self.assertEqual(chk_synced["code_review"]["passed"], 2)

        # R01: 仅把本 Work standard 提到 3 -> 同快照保留原 2 轮，缺 1 轮，补第 3 位独立审查者即达标
        self._set_work_rounds(standard=3)
        chk_need3 = self.call("task", "check", uid, code=4)
        self.assertEqual(chk_need3["code_review"],
                         {"required": 3, "passed": 2, "remaining": 1, "blocked": 0, "ready": False, "binding_id": bid2})
        cur_rev = self.call("task", "show", uid)["rev"]
        self.call("task", "advance", uid, "--rev", cur_rev, "--review", "pass",
                  "--reviewer", "host:sess-g", "--review-of", bid2)
        self.assertTrue(self.call("task", "check", uid, code=4)["code_review"]["ready"])
        # 同版重测保留 3 轮审查
        self.call("gate", "run", "backend", tree)
        self.assertEqual(self.call("task", "check", uid, code=4)["code_review"],
                         {"required": 3, "passed": 3, "remaining": 0, "blocked": 0, "ready": True, "binding_id": bid2})

        # R06: 风险等级从 light 升级到 standard -> binding_id 变化且轮数自动切到 standard
        self._set_work_rounds(standard=2)
        light_uid = self.create("--branch", "demo", title="升级切换轮数")["id"]
        self.call("gate", "run", "backend", tree, "--task", light_uid)
        l_ctx = self.call("context", "--task", light_uid)
        self.assertEqual(l_ctx["review_target"]["required"], 1)
        self.call("task", "advance", light_uid, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:l1", "--review-of", l_ctx["review_target"]["binding_id"])
        self.assertTrue(self.call("task", "check", light_uid)["ready"])
        # 升级风险到 standard -> 旧 light 审查失效，需要 2 轮
        self.call("task", "advance", light_uid, "--rev", 3, "--risk", "auth")
        up_chk = self.call("task", "check", light_uid, code=4)
        self.assertEqual(up_chk["code_review"],
                         {"required": 2, "passed": 0, "remaining": 2, "blocked": 0, "ready": False,
                          "binding_id": self.review_binding_id(light_uid)})
        self.assertIn("missing_code_review", up_chk["gaps"])
        # 旧 light binding_id 登记冲突
        self.call("task", "advance", light_uid, "--rev", 4, "--review", "pass",
                  "--reviewer", "host:l2", "--review-of", l_ctx["review_target"]["binding_id"],
                  code=3, error="CONFLICT")
        # 盲审回归 1：light 存在阻塞审查时，禁止通过手动 --level standard 切换清空阻塞，且 gate run --review pass 同阻塞者须在测试前拒绝不留 pending
        blk_uid = self.create("--branch", "demo", title="禁止手切等级清阻塞")["id"]
        self.call("gate", "run", "backend", tree, "--task", blk_uid)
        blk_bid = self.review_binding_id(blk_uid)
        self.call("task", "advance", blk_uid, "--rev", 2, "--review", "blocked",
                  "--reviewer", "host:blk-a", "--review-of", blk_bid)
        self.call("task", "advance", blk_uid, "--rev", 3, "--level", "standard", code=2, error="INVALID_STATE")
        self.call("gate", "run", "backend", tree, "--task", blk_uid,
                  "--review", "pass", "--reviewer", "host:blk-a", "--review-of", blk_bid, code=2, error="INVALID_STATE")
        self.assertNotIn("gate_rechecks", self.call("task", "show", blk_uid))

    def test_p1_01_late_old_review_cannot_overwrite_new_block_and_p1_02_acceptance_rebind(self):
        # P1-01: 版本 A 通过门禁和审查 -> 提交版本 B -> B 被审查者拦下 -> A 的迟到审查绝不能覆盖 B 的阻塞！
        self._set_work_rounds(standard=1)
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo", title="P1-01 迟到旧审不能覆盖新版阻塞")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid)
        bid_a = self.review_binding_id(uid)
        self.call("task", "advance", uid, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:rev-a1", "--review-of", bid_a)
        self.assertTrue(self.call("task", "check", uid)["ready"])

        # 提交版本 B，context --task --tree 显示新目标 B 且自带 B 的进度 (passed=0, ready=False)，并提示与已存进度 A 版本不同
        self.commit(tree, "version-b.txt")
        ctx_b = self.call("context", "--task", uid, "--tree", tree)
        bid_b = ctx_b["review_target"]["binding_id"]
        self.assertNotEqual(bid_a, bid_b)
        self.assertEqual(ctx_b["review_target"]["passed"], 0)
        self.assertEqual(ctx_b["review_target"]["remaining"], 1)
        self.assertFalse(ctx_b["review_target"]["ready"])
        self.assertEqual(ctx_b["check"]["code_review"]["binding_id"], bid_a)
        self.assertTrue(any("--tree" in w for w in ctx_b["check"].get("evidence_warnings", [])))
        # --view review 绝不向盲审者泄露 passed/remaining/blocked/ready 进度
        rev_b = self.call("context", "--task", uid, "--view", "review", "--tree", tree)
        self.assertEqual(rev_b["review_target"]["binding_id"], bid_b)
        for hidden in ("passed", "remaining", "blocked", "ready"):
            self.assertNotIn(hidden, rev_b["review_target"])

        # 独立审查者拦下 B
        self.call("task", "advance", uid, "--rev", 3, "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:rev-b1", "--review-of", bid_b,
                  "--decision", "B 存在严重并发缺陷")
        # 此时 doc.commits 仍停在 A（已被 B 取代），不传 --tree 的 context 不再吐出必然 CONFLICT 的旧 bid_a
        ctx_no_tree = self.call("context", "--task", uid)
        self.assertNotIn("review_target", ctx_no_tree)
        # A 的另一份审查迟到（不带 --tree，依赖仍停在 A 的 doc.commits）-> 必须 CONFLICT，保留 B 的阻塞！
        self.call("task", "advance", uid, "--rev", 4, "--review", "pass",
                  "--reviewer", "host:rev-a2", "--review-of", bid_a, code=3, error="CONFLICT")
        # 重跑 B 门禁并再由另一人普通 pass，B 仍因 rev-b1 阻塞而不可完成
        self.call("gate", "run", "backend", tree, "--task", uid)
        cur_rev = self.call("task", "show", uid)["rev"]
        self.call("task", "advance", uid, "--rev", cur_rev, "--review", "pass",
                  "--reviewer", "host:rev-b2", "--review-of", bid_b)
        chk_b = self.call("task", "check", uid, code=4)
        self.assertIn("blocked_code_review", chk_b["gaps"])
        self.assertEqual(chk_b["code_review"]["binding_id"], bid_b)
        self.call("task", "complete", uid, "--rev", cur_rev + 1, code=4)

    def test_p1_02_acceptance_rebind_and_legacy_digest_compat(self):
        # P1-02: 修改验收条件或新增固定用例 -> binding_id 变化，旧审查失效；普通 --decision 不影响
        self._set_work_rounds(standard=1)
        tree = self.gate_fixture()
        uid2 = self.create("--branch", "demo", "--acceptance", "原验收要求", title="P1-02 验收范围绑定")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid2)
        bid_acc1 = self.review_binding_id(uid2)
        self.call("task", "advance", uid2, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:acc-a", "--review-of", bid_acc1)
        self.assertTrue(self.call("task", "check", uid2)["ready"])
        # 普通进度决策不令审查失效
        self.call("task", "advance", uid2, "--rev", 3, "--decision", "补充日志")
        self.assertEqual(self.review_binding_id(uid2), bid_acc1)
        self.assertTrue(self.call("task", "check", uid2)["ready"])
        # 修改验收条件 -> binding_id 变化，必须重审
        self.call("task", "advance", uid2, "--rev", 4, "--acceptance", "原验收要求 + 新增幂等与重试上限")
        bid_acc2 = self.review_binding_id(uid2)
        self.assertNotEqual(bid_acc1, bid_acc2)
        chk_acc = self.call("task", "check", uid2, code=4)
        self.assertIn("missing_code_review", chk_acc["gaps"])
        self.call("task", "complete", uid2, "--rev", 5, code=4)
        # 按新验收条件重新审查通过后，新增固定用例不再令已通过的代码审查失效（仅独立触发用例证据缺口）
        self.call("task", "advance", uid2, "--rev", 5, "--review", "pass",
                  "--reviewer", "host:acc-b", "--review-of", bid_acc2)
        self.assertTrue(self.call("task", "check", uid2)["ready"])
        ref = self.case()
        self.call("task", "link", uid2, "--rev", 6, "--link", ref)
        self.assertEqual(self.review_binding_id(uid2), bid_acc2)
        chk_after_case = self.call("task", "check", uid2, code=4)
        self.assertNotIn("missing_code_review", chk_after_case["gaps"])
        self.assertIn(ref + ":missing_evidence", chk_after_case["gaps"])
        self.assertTrue(chk_after_case["code_review"]["ready"])

        # 向后兼容 1：历史已落盘且 acceptance_digest 含 cases（非空）的活跃任务，升级后代码审查仍有效且 context 无误报 --tree 告警；改 acceptance 则失效
        from workflow import core as wf_core, store as wf_store
        from workflow.ext.coding import levels as coding_levels
        t2_path = self.home / "tasks" / (uid2 + ".md")
        t2_doc = wf_store.parse(t2_path.read_text(encoding="utf-8"), "task", uid2)
        legacy_acc = wf_core.digest([t2_doc["acceptance"].strip(), sorted(t2_doc["cases"])])
        legacy_bid = coding_levels.review_binding_id(
            "demo", t2_doc, t2_doc["code_review"], level=t2_doc["level"], acceptance_digest=legacy_acc,
        )
        t2_doc["code_review"]["acceptance_digest"] = legacy_acc
        t2_doc["code_review"]["binding_id"] = legacy_bid
        t2_path.write_text(wf_store.render(t2_doc), encoding="utf-8")
        self.call("index", "rebuild")
        ctx_legacy_active = self.call("context", "--task", uid2)
        self.assertNotIn("missing_code_review", ctx_legacy_active["check"]["gaps"])
        self.assertTrue(ctx_legacy_active["check"]["code_review"]["ready"])
        self.assertFalse(any("--tree" in w for w in ctx_legacy_active["check"].get("evidence_warnings", [])))
        ctx_legacy_tree = self.call("context", "--task", uid2, "--tree", tree)
        self.assertFalse(any("--tree" in w for w in ctx_legacy_tree["check"].get("evidence_warnings", [])))
        self.call("task", "advance", uid2, "--rev", 7, "--acceptance", "再次修改验收标准")
        self.assertIn("missing_code_review", self.call("task", "check", uid2, code=4)["gaps"])

        # 向后兼容 2：历史已落盘且 cases 为空列表（digest([acc, []])）的活跃与已完成 V2 任务，升级后代码审查同样有效
        uid_empty_legacy = self.create("--branch", "demo", "--acceptance", "空用例历史任务", title="空用例历史 V2 兼容")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid_empty_legacy)
        bid_el = self.review_binding_id(uid_empty_legacy)
        self.call("task", "advance", uid_empty_legacy, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:el-1", "--review-of", bid_el)
        tel_path = self.home / "tasks" / (uid_empty_legacy + ".md")
        tel_doc = wf_store.parse(tel_path.read_text(encoding="utf-8"), "task", uid_empty_legacy)
        empty_legacy_acc = wf_core.digest([tel_doc["acceptance"].strip(), []])
        empty_legacy_bid = coding_levels.review_binding_id(
            "demo", tel_doc, tel_doc["code_review"], level=tel_doc["level"], acceptance_digest=empty_legacy_acc,
        )
        tel_doc["code_review"]["acceptance_digest"] = empty_legacy_acc
        tel_doc["code_review"]["binding_id"] = empty_legacy_bid
        tel_path.write_text(wf_store.render(tel_doc), encoding="utf-8")
        self.call("index", "rebuild")
        self.assertTrue(self.call("task", "check", uid_empty_legacy)["ready"])
        self.call("task", "complete", uid_empty_legacy, "--rev", 3)
        self.assertTrue(self.call("task", "check", uid_empty_legacy)["ready"])

        # 向后兼容 3：升级前处于 blocked 或 1/2 pass 的活跃任务，用新 binding_id 写入时必须原地承接记录（不可绕过 blocked、可 --resolve-review、不丢 1/2 轮次）
        self._set_work_rounds(standard=2)
        uid_leg_blk = self.create("--branch", "demo", "--level", "standard",
                                  "--acceptance", "升级前阻塞承接", title="旧摘要阻塞与多轮续审承接")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid_leg_blk)
        bid_lb = self.review_binding_id(uid_leg_blk)
        self.call("task", "advance", uid_leg_blk, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:lb-p1", "--review-of", bid_lb)
        self.call("task", "advance", uid_leg_blk, "--rev", 3, "--review", "blocked",
                  "--reviewer", "host:lb-blk", "--review-of", bid_lb)
        tlb_path = self.home / "tasks" / (uid_leg_blk + ".md")
        tlb_doc = wf_store.parse(tlb_path.read_text(encoding="utf-8"), "task", uid_leg_blk)
        lb_old_acc = wf_core.digest([tlb_doc["acceptance"].strip(), []])
        lb_old_bid = coding_levels.review_binding_id(
            "demo", tlb_doc, tlb_doc["code_review"], level=tlb_doc["level"], acceptance_digest=lb_old_acc,
        )
        tlb_doc["code_review"]["acceptance_digest"] = lb_old_acc
        tlb_doc["code_review"]["binding_id"] = lb_old_bid
        tlb_doc["_blocked_review_bindings"] = [lb_old_bid]
        tlb_path.write_text(wf_store.render(tlb_doc), encoding="utf-8")
        self.call("index", "rebuild")
        new_bid_lb = self.review_binding_id(uid_leg_blk)
        self.assertNotEqual(new_bid_lb, lb_old_bid)
        # 同一阻塞者普通 pass 被拒，绝不可清空旧 blocked
        self.call("task", "advance", uid_leg_blk, "--rev", 4, "--review", "pass",
                  "--reviewer", "host:lb-blk", "--review-of", new_bid_lb, code=2, error="INVALID_STATE")
        # 另一审查者普通 pass 仍保留旧 blocked 与第 1 轮 pass，不能绕过阻塞
        self.call("task", "advance", uid_leg_blk, "--rev", 4, "--review", "pass",
                  "--reviewer", "host:lb-p2", "--review-of", new_bid_lb)
        chk_still = self.call("task", "check", uid_leg_blk, code=4)
        self.assertIn("blocked_code_review", chk_still["gaps"])
        self.assertEqual(chk_still["code_review"]["passed"], 2)
        self.assertEqual(chk_still["code_review"]["blocked"], 1)
        # 新独立审查者用 --resolve-review 正常解除旧阻塞并达成 ready
        self.call("task", "advance", uid_leg_blk, "--rev", 5, "--review", "pass",
                  "--reviewer", "host:lb-res", "--review-of", new_bid_lb,
                  "--resolve-review", "host:lb-blk", "--decision", "核实误报解除")
        chk_res = self.call("task", "check", uid_leg_blk, code=4)
        self.assertTrue(chk_res["code_review"]["ready"])
        self.assertEqual(chk_res["code_review"]["blocked"], 0)
        self.assertEqual(self.call("context", "--task", uid_leg_blk)["review_target"]["rework_rounds"], 0)

    def test_p1_03_historical_done_and_post_fix_gate_and_base_drift(self):
        from workflow import store as wf_store
        self._set_work_rounds(standard=1)
        tree = self.gate_fixture()
        # P2-1: 已完成的旧版单结论交付任务，只读检查应按历史标准通过而非误报 missing_code_review
        uid3 = self.create("--branch", "demo", title="P2-1 历史完成任务只读")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid3, *self.review_flags(uid3, tree))
        self.call("task", "complete", uid3, "--rev", 2)
        t3_path = self.home / "tasks" / (uid3 + ".md")
        t3_doc = wf_store.parse(t3_path.read_text(encoding="utf-8"), "task", uid3)
        t3_doc["code_review"] = {
            "verdict": "pass", "repos": ["backend"],
            "commits": t3_doc["commits"], "baselines": t3_doc["baselines"], "scope": t3_doc["policies"],
        }
        t3_path.write_text(wf_store.render(t3_doc), encoding="utf-8")
        self.call("index", "rebuild")
        chk_done = self.call("task", "check", uid3)
        self.assertTrue(chk_done["ready"])
        self.assertTrue(chk_done["code_review"]["historical"])
        self.assertNotIn("missing_code_review", chk_done["gaps"])

        # P1 回归（修复后先跑门禁再登审）：A 盲审 blocked -> 修复提交 B -> B 先跑完门禁 -> B 登记审查通过（无 --tree / 带 --tree）均正常放行，且迟到 A 仍被拒
        uid4 = self.create("--branch", "demo", title="P1 修复后先测再审正常放行")["id"]
        bid4_a = self.review_binding_id(uid4, tree)
        self.call("task", "advance", uid4, "--rev", 1, "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:p1-a", "--review-of", bid4_a,
                  "--decision", "发现阻塞问题")
        self.commit(tree, "fix-for-p1.txt")
        self.call("gate", "run", "backend", tree, "--task", uid4)
        ctx4_b = self.call("context", "--task", uid4)
        bid4_b = ctx4_b["review_target"]["binding_id"]
        self.assertNotEqual(bid4_a, bid4_b)
        self.assertEqual(ctx4_b["review_target"]["passed"], 0)
        self.assertFalse(ctx4_b["review_target"]["ready"])
        cur_rev4 = self.call("task", "show", uid4)["rev"]
        self.call("task", "advance", uid4, "--rev", cur_rev4,
                  "--review", "pass", "--reviewer", "host:p1-b", "--review-of", bid4_b)
        self.assertTrue(self.call("task", "check", uid4)["ready"])
        # 此时迟到的 A 审查仍被拒绝
        self.call("task", "advance", uid4, "--rev", cur_rev4 + 1,
                  "--review", "pass", "--reviewer", "host:p1-late", "--review-of", bid4_a,
                  code=3, error="CONFLICT")
        self.assertEqual(self.call("task", "complete", uid4, "--rev", cur_rev4 + 1)["status"], "done")

        # Blocker 回归（同提交基线漂移）：(A, base1) 跑通门禁 -> origin/main 推进至 base2 -> (A, base2) 经 --tree 登记 blocked -> 迟到的 (A, base1) pass 必须被 CONFLICT 拒掉，不能覆盖 base2 的阻塞！
        uid5 = self.create("--branch", "demo", title="Blocker 同提交基线漂移防覆盖")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid5)
        bid5_base1 = self.review_binding_id(uid5)
        self.git(tree, "switch", "-q", "main")
        self.git(tree, "commit", "-qm", "upstream-drift", "--allow-empty")
        self.git(tree, "push", "-q", "origin", "main")
        self.git(tree, "switch", "-q", "demo")
        bid5_base2 = self.review_binding_id(uid5, tree)
        self.assertNotEqual(bid5_base1, bid5_base2)
        self.call("task", "advance", uid5, "--rev", 2, "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:drift-b1", "--review-of", bid5_base2,
                  "--decision", "与新基线存在行为冲突")
        self.assertNotIn("review_target", self.call("context", "--task", uid5))
        self.call("task", "advance", uid5, "--rev", 3,
                  "--review", "pass", "--reviewer", "host:drift-late", "--review-of", bid5_base1,
                  code=3, error="CONFLICT")
        # 即使尚未对 base2 重跑门禁，task check 也必须立即暴露 base2 的 blocked_code_review，不被旧门禁掩盖
        chk5_before = self.call("task", "check", uid5, code=4)
        self.assertIn("blocked_code_review", chk5_before["gaps"])
        self.assertEqual(chk5_before["code_review"]["binding_id"], bid5_base2)
        self.assertEqual(chk5_before["code_review"]["blocked"], 1)
        # 重跑门禁追上 base2 后，task check 仍保持 blocked_code_review 并拦截完结
        self.call("gate", "run", "backend", tree, "--task", uid5)
        chk5 = self.call("task", "check", uid5, code=4)
        self.assertIn("blocked_code_review", chk5["gaps"])
        self.assertEqual(chk5["code_review"]["binding_id"], bid5_base2)

    def test_p1_04_revert_to_historical_commit_aba_revalidation(self):
        self._set_work_rounds(standard=1)
        tree = self.gate_fixture()
        # Item 01 回归（A -> B -> A 切回历史提交）：
        # 场景 1（先测后审）：A 审过 -> B 门禁通过 -> 切回 A 跑门禁 -> 旧 A 通过不能放行、新 A 可登记 blocked 并拦截结案、迟到旧 A 报 CONFLICT
        sha_a = self.git(tree, "rev-parse", "HEAD")
        uid6 = self.create("--branch", "demo", title="A-B-A 切回历史提交（先测后审）")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid6)
        bid6_a0 = self.review_binding_id(uid6)
        self.call("task", "advance", uid6, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:aba-a1", "--review-of", bid6_a0)
        self.assertTrue(self.call("task", "check", uid6)["ready"])
        self.commit(tree, "aba-b.txt")
        self.call("gate", "run", "backend", tree, "--task", uid6)
        # 切回历史提交 A 并重跑门禁
        self.git(tree, "reset", "--hard", "-q", sha_a)
        self.call("gate", "run", "backend", tree, "--task", uid6)
        # 旧 A 的 pass 不可复活放行
        chk6_a = self.call("task", "check", uid6, code=4)
        self.assertIn("missing_code_review", chk6_a["gaps"])
        ctx6_a = self.call("context", "--task", uid6)
        bid6_a1 = ctx6_a["review_target"]["binding_id"]
        self.assertNotEqual(bid6_a0, bid6_a1)
        self.assertEqual(ctx6_a["review_target"]["passed"], 0)
        self.assertFalse(ctx6_a["review_target"]["ready"])
        # 迟到的旧 A 绑定仍报 CONFLICT
        cur_rev6 = self.call("task", "show", uid6)["rev"]
        self.call("task", "advance", uid6, "--rev", cur_rev6, "--review", "pass",
                  "--reviewer", "host:aba-late", "--review-of", bid6_a0, code=3, error="CONFLICT")
        # 新 A 绑定登记 blocked 成功并禁止结案
        self.call("task", "advance", uid6, "--rev", cur_rev6, "--review", "blocked",
                  "--reviewer", "host:aba-blk", "--review-of", bid6_a1, "--decision", "切回旧提交缺少兼容修复")
        self.assertIn("blocked_code_review", self.call("task", "check", uid6, code=4)["gaps"])
        self.call("task", "complete", uid6, "--rev", cur_rev6 + 1, code=4)

        # 场景 2（先审后测 + 同版重测保留进度）：A 审过 -> B 审过 -> 切回 A 先用 --tree 重审通过 -> 补跑门禁 -> 同版再次重跑门禁仍保留审查并可结案
        uid7 = self.create("--branch", "demo", title="A-B-A 切回历史提交（先审后测）")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid7)
        bid7_a0 = self.review_binding_id(uid7)
        self.call("task", "advance", uid7, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:aba2-a0", "--review-of", bid7_a0)
        self.commit(tree, "aba2-b.txt")
        self.call("gate", "run", "backend", tree, "--task", uid7)
        bid7_b0 = self.review_binding_id(uid7)
        rev7_b = self.call("task", "show", uid7)["rev"]
        self.call("task", "advance", uid7, "--rev", rev7_b, "--review", "pass",
                  "--reviewer", "host:aba2-b0", "--review-of", bid7_b0)
        self.assertTrue(self.call("task", "check", uid7)["ready"])
        # 切回 A（先审后测：未跑 A 门禁前直接用 --tree 获取新目标）
        self.git(tree, "reset", "--hard", "-q", sha_a)
        ctx7_a1 = self.call("context", "--task", uid7, "--tree", tree)
        bid7_a1 = ctx7_a1["review_target"]["binding_id"]
        self.assertNotIn(bid7_a1, (bid7_a0, bid7_b0))
        self.assertEqual(ctx7_a1["review_target"]["passed"], 0)
        self.assertEqual(ctx7_a1["review_target"]["remaining"], 1)
        # 迟到的旧 bid7_a0 即使传 --tree 仍被拒绝
        rev7_a1 = self.call("task", "show", uid7)["rev"]
        self.call("task", "advance", uid7, "--rev", rev7_a1, "--tree", tree,
                  "--review", "pass", "--reviewer", "host:aba2-stale", "--review-of", bid7_a0,
                  code=3, error="CONFLICT")
        # 用新目标 bid7_a1 登记审查通过，再补跑门禁 + 正常同版重跑门禁 -> 审查保留且可直接结案
        self.call("task", "advance", uid7, "--rev", rev7_a1, "--tree", tree,
                  "--review", "pass", "--reviewer", "host:aba2-a1", "--review-of", bid7_a1)
        self.call("gate", "run", "backend", tree, "--task", uid7)
        self.assertTrue(self.call("task", "check", uid7)["ready"])
        self.call("gate", "run", "backend", tree, "--task", uid7)
        self.assertTrue(self.call("task", "check", uid7)["ready"])
        self.assertEqual(self.review_binding_id(uid7), bid7_a1)
        final_rev7 = self.call("task", "show", uid7)["rev"]
        self.assertEqual(self.call("task", "complete", uid7, "--rev", final_rev7)["status"], "done")

    def test_concurrent_gate_and_review_after_commit_update(self):
        """换版后门禁与独立审查并行、双仓门禁并行均可安全合并；真实过期冲突拒绝合入且不残留 pending_gate。"""
        import concurrent.futures
        import time

        self._set_work_rounds(standard=1)
        backend_tree = self.gate_fixture("backend", "demo")
        admin_tree = self.gate_fixture("admin", "demo")
        sync_dir = self.root / "sync"
        sync_dir.mkdir()
        repo_names = {r["alias"]: r["name"] for r in json.loads((self.home / "config/repos.json").read_text())["repos"]}

        def set_fast_runner(alias):
            runner = self.home / "env" / repo_names[alias] / "local/test.sh"
            runner.write_text('#!/bin/sh\necho \'{"unit":3}\' > "$HOME_TEST_RESULTS"\n', encoding="utf-8")

        def set_wait_runner(alias, started_flag, release_flag):
            runner = self.home / "env" / repo_names[alias] / "local/test.sh"
            runner.write_text(f"""#!/bin/sh
touch "{started_flag}"
i=0
while [ ! -f "{release_flag}" ] && [ "$i" -lt 200 ]; do
  sleep 0.05
  i=$((i + 1))
done
echo '{{"unit":3}}' > "$HOME_TEST_RESULTS"
""", encoding="utf-8")

        def wait_for(flag_path):
            for _ in range(200):
                if flag_path.exists():
                    return
                time.sleep(0.05)
            self.fail(f"timed out waiting for {flag_path}")

        # 场景 1 & 2：提交 A 已通过门禁与审查 -> 提交 B 后并行跑门禁与独立审查（pass / blocked）-> 门禁合并成功，无 pending_gate
        for verdict in ("pass", "blocked"):
            uid = self.create("--branch", "demo", title=f"换版并发门禁+审查-{verdict}")["id"]
            # 先以快速 runner 完成 A 门禁与审查
            set_fast_runner("backend")
            self.call("gate", "run", "backend", backend_tree, "--task", uid)
            bid_a = self.review_binding_id(uid)
            self.call("task", "advance", uid, "--rev", 2, "--review", "pass",
                      "--reviewer", f"host:conc-a-{verdict}", "--review-of", bid_a)
            self.assertTrue(self.call("task", "check", uid)["ready"])

            # 换版到 B，启动阻塞式门禁，同时在门禁执行期间登记 B 的独立审查
            self.commit(backend_tree, f"conc-{verdict}-b.txt")
            started = sync_dir / f"started-{verdict}"
            release = sync_dir / f"release-{verdict}"
            set_wait_runner("backend", started, release)
            bid_b = self.review_binding_id(uid, backend_tree)
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                fut = pool.submit(self.raw, "gate", "run", "backend", backend_tree, "--task", uid)
                wait_for(started)
                rev_mid = self.call("task", "show", uid)["rev"]
                extra = ("--decision", "B 存在并发缺陷") if verdict == "blocked" else ()
                self.call("task", "advance", uid, "--rev", rev_mid, "--tree", backend_tree,
                          "--review", verdict, "--reviewer", f"host:conc-b-{verdict}", "--review-of", bid_b, *extra)
                release.write_text("go", encoding="utf-8")
                res = fut.result(timeout=20)
            self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
            self.assertNotIn("gate_rechecks", self.call("task", "show", uid))
            if verdict == "pass":
                self.assertTrue(self.call("task", "check", uid)["ready"])
            else:
                chk = self.call("task", "check", uid, code=4)
                self.assertEqual(chk["gaps"], ["blocked_code_review"])

        # 场景 3：双仓（backend + admin）换版后并行跑门禁 -> 两仓均正常合并，无 CONFLICT 与 pending_gate
        set_fast_runner("backend")
        set_fast_runner("admin")
        uid_dual = self.call("task", "create", "--repo", "backend", "--repo", "admin",
                             "--branch", "demo", "--title", "双仓换版并行门禁")["id"]
        self.call("gate", "run", "backend", backend_tree, "--task", uid_dual)
        self.call("gate", "run", "admin", admin_tree, "--task", uid_dual)
        self.commit(backend_tree, "dual-b1.txt")
        self.commit(admin_tree, "dual-b2.txt")
        st_be, rel_be = sync_dir / "dual-st-be", sync_dir / "dual-rel-be"
        st_ad, rel_ad = sync_dir / "dual-st-ad", sync_dir / "dual-rel-ad"
        set_wait_runner("backend", st_be, rel_be)
        set_wait_runner("admin", st_ad, rel_ad)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            f_be = pool.submit(self.raw, "gate", "run", "backend", backend_tree, "--task", uid_dual)
            f_ad = pool.submit(self.raw, "gate", "run", "admin", admin_tree, "--task", uid_dual)
            wait_for(st_be)
            wait_for(st_ad)
            rel_be.write_text("go", encoding="utf-8")
            self.assertEqual(f_be.result(timeout=20).returncode, 0)
            rel_ad.write_text("go", encoding="utf-8")
            r_ad = f_ad.result(timeout=20)
            self.assertEqual(r_ad.returncode, 0, (r_ad.stdout, r_ad.stderr))
        self.assertNotIn("gate_rechecks", self.call("task", "show", uid_dual))
        self.assertEqual(
            self.call("task", "show", uid_dual)["commits"],
            {"backend": self.git(backend_tree, "rev-parse", "HEAD"),
             "admin": self.git(admin_tree, "rev-parse", "HEAD")},
        )

        # 场景 4：真实冲突（门禁执行期间并发 --add-repo admin 改变任务范围）-> attach 阶段返回 CONFLICT，且不再残留 pending_gate（转为 failed_gate）
        set_fast_runner("backend")
        uid_stale = self.create("--branch", "demo", title="门禁并发冲突清理 pending_gate")["id"]
        self.call("gate", "run", "backend", backend_tree, "--task", uid_stale)
        st_old, rel_old = sync_dir / "stale-st", sync_dir / "stale-rel"
        set_wait_runner("backend", st_old, rel_old)
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            f_old = pool.submit(self.raw, "gate", "run", "backend", backend_tree, "--task", uid_stale)
            wait_for(st_old)
            rev_stale = self.call("task", "show", uid_stale)["rev"]
            self.call("task", "advance", uid_stale, "--rev", rev_stale, "--add-repo", "admin")
            rel_old.write_text("go", encoding="utf-8")
            r_old = f_old.result(timeout=20)
        self.assertEqual(r_old.returncode, 3, (r_old.stdout, r_old.stderr))
        chk_stale = self.call("task", "check", uid_stale, code=4)
        self.assertNotIn("backend:pending_gate", chk_stale["gaps"])
        self.assertIn("backend:failed_gate", chk_stale["gaps"])

        # 同时验证 _can_merge_concurrent 会拦截“在途旧提交 A 门禁 vs 已登记新提交 B 审查”
        from workflow.ext.coding import delivery as coding_delivery, levels as coding_levels
        sha_a = self.git(backend_tree, "rev-parse", "HEAD")
        task_snap = {
            "status": "active", "type": "delivery", "repos": ["backend"],
            "gates": {"backend": "VER-1"}, "commits": {"backend": sha_a},
            "baselines": {"backend": "base1"}, "policies": {"backend": "pol1"},
            "candidate": sha_a, "candidate_reset": 0, "gate_rechecks": {"backend": {"status": "running", "id": "r1"}},
        }
        old_with_b = dict(
            task_snap,
            code_review={"repos": ["backend"], "commits": {"backend": "b" * 40}, "baselines": {"backend": "base1"}, "scope": {"backend": "pol1"}},
            _superseded_commits=[coding_levels.commits_digest({"backend": sha_a})],
        )
        work_obj = {"name": "demo", "pack": "coding", "repos": ["backend", "admin"]}
        self.assertFalse(coding_delivery._can_merge_concurrent(
            old_with_b, task_snap, "backend", "demo", None, True,
            work=work_obj, pin={"sha": sha_a, "base": "base1", "policy": "pol1"},
        ))

    def test_max_rework_rounds_config_tracking_resolve_limit_warning_and_telemetry(self):
        tree = self.gate_fixture()
        # 1. 非法 max_rework_rounds 被 workflow 配置校验拒绝
        wf_path = self.home / "config/workflow.json"
        for bad_cap in ({"light": 0}, {"standard": True}, {"unknown": 1}, "2"):
            wf_path.write_text(json.dumps({
                "schema": 1,
                "task_types": {"delivery": {"guard_config": {"code_review": {"max_rework_rounds": bad_cap}}}},
            }), encoding="utf-8")
            self.call("context", code=2, error="INVALID_DATA")

        # 2. Work 可按需将 standard 上限收紧或保持为 2，且低于 Pack 默认 light/standard 不受反向限制
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "delivery": {
                    "guard_config": {
                        "code_review": {
                            "rounds": {"standard": 2},
                            "max_rework_rounds": {"standard": 2, "light": 1},
                        }
                    }
                }
            },
        }), encoding="utf-8")

        uid = self.create("--branch", "demo", "--level", "standard",
                          "--acceptance", "测试返工上限与遥测", title="验证审查返工上限")["id"]
        # 初始先审后测：--tree 取 review_target，默认视图可见 rework 字段，--view review 严格隐藏
        ctx0 = self.call("context", "--task", uid, "--tree", tree)
        rt0 = ctx0["review_target"]
        self.assertEqual(rt0["rework_rounds"], 0)
        self.assertEqual(rt0["max_rework_rounds"], 2)
        self.assertFalse(rt0["rework_limit_reached"])
        rev_ctx0 = self.call("context", "--task", uid, "--view", "review", "--tree", tree)
        for hidden in ("rework_rounds", "max_rework_rounds", "rework_limit_reached"):
            self.assertNotIn(hidden, rev_ctx0["review_target"])

        # 3. 同一版本被两位审查员 blocked 仅计 1 轮；--resolve-review 全部解除后返工计数归零（误报不耗预算）
        bid1 = rt0["binding_id"]
        r1 = self.invoke("task", "advance", uid, "--rev", 1, "--tree", tree,
                         "--review", "blocked", "--reviewer", "host:r1a", "--review-of", bid1)
        self.assertEqual(r1["warnings"], [])
        self.call("task", "advance", uid, "--rev", r1["result"]["rev"], "--tree", tree,
                  "--review", "blocked", "--reviewer", "host:r1b", "--review-of", bid1)
        ctx_after_r1 = self.call("context", "--task", uid, "--tree", tree)
        self.assertEqual(ctx_after_r1["review_target"]["rework_rounds"], 1)
        self.assertFalse(ctx_after_r1["review_target"]["rework_limit_reached"])
        # 先解除 1 个，仍有另 1 个未解除 -> 仍计 1 轮
        res1 = self.call("task", "advance", uid, "--rev", ctx_after_r1["task"]["rev"], "--tree", tree,
                         "--review", "pass", "--reviewer", "host:res1", "--review-of", bid1,
                         "--resolve-review", "host:r1a", "--decision", "误报1")
        self.assertEqual(self.call("context", "--task", uid, "--tree", tree)["review_target"]["rework_rounds"], 1)
        # 解除第 2 个 -> 当前版本已无阻塞 -> 误报不占用返工轮次，rework_rounds 回到 0
        res2 = self.call("task", "advance", uid, "--rev", res1["rev"], "--tree", tree,
                         "--review", "pass", "--reviewer", "host:res2", "--review-of", bid1,
                         "--resolve-review", "host:r1b", "--decision", "误报2")
        self.assertEqual(self.call("context", "--task", uid, "--tree", tree)["review_target"]["rework_rounds"], 0)

        # 4. 真实发生两轮不同提交的 blocked -> 触达 max_rework_rounds=2，advance / context / check 全部亮熔断告警
        self.commit(tree, "rework-1.txt")
        bid2 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        b2 = self.invoke("task", "advance", uid, "--rev", res2["rev"], "--tree", tree,
                         "--review", "blocked", "--reviewer", "host:r2", "--review-of", bid2)
        self.assertFalse(any("打回已达上限" in w for w in b2["warnings"]))

        self.commit(tree, "rework-2.txt")
        bid3 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        b3 = self.invoke("task", "advance", uid, "--rev", b2["result"]["rev"], "--tree", tree,
                         "--review", "blocked", "--reviewer", "host:r3", "--review-of", bid3)
        self.assertTrue(any("打回已达上限（2/2 轮）" in w for w in b3["warnings"]), b3["warnings"])

        ctx_lim = self.invoke("context", "--task", uid, "--tree", tree)
        self.assertEqual(ctx_lim["result"]["review_target"]["rework_rounds"], 2)
        self.assertTrue(ctx_lim["result"]["review_target"]["rework_limit_reached"])
        self.assertTrue(any("打回已达上限（2/2 轮）" in w for w in ctx_lim["warnings"]))
        self.assertTrue(any("打回已达上限（2/2 轮）" in w for w in ctx_lim["result"]["check"]["evidence_warnings"]))

        # 5. 达上限经人工拍板修复后，新版本 pass 达到 ready 后不再输出熔断告警，也不重复记录 rework_limit_reached
        self.commit(tree, "rework-final-pass.txt")
        bid4 = self.call("context", "--task", uid, "--tree", tree)["review_target"]["binding_id"]
        p1 = self.invoke("task", "advance", uid, "--rev", b3["result"]["rev"], "--tree", tree,
                         "--review", "pass", "--reviewer", "host:p1", "--review-of", bid4)
        self.assertFalse(any("打回已达上限" in w for w in p1["warnings"]))
        p2 = self.invoke("task", "advance", uid, "--rev", p1["result"]["rev"], "--tree", tree,
                         "--key", "p2-idempotent",
                         "--review", "pass", "--reviewer", "host:p2", "--review-of", bid4)
        self.assertFalse(any("打回已达上限" in w for w in p2["warnings"]))
        # 幂等重放（replayed）与重复无变更（unchanged）不应重复写入审查遥测
        self.assertTrue(self.call("task", "advance", uid, "--rev", p1["result"]["rev"], "--tree", tree,
                                  "--key", "p2-idempotent",
                                  "--review", "pass", "--reviewer", "host:p2", "--review-of", bid4)["replayed"])
        self.assertTrue(self.call("task", "advance", uid, "--rev", p2["result"]["rev"], "--tree", tree,
                                  "--review", "pass", "--reviewer", "host:p2", "--review-of", bid4)["unchanged"])
        ctx_ready = self.invoke("context", "--task", uid, "--tree", tree)
        self.assertTrue(ctx_ready["result"]["review_target"]["ready"])
        self.assertTrue(ctx_ready["result"]["review_target"]["rework_limit_reached"])
        self.assertFalse(any("打回已达上限" in w for w in ctx_ready["warnings"]))

        # 6. 验证 gate run --review blocked 也会透传熔断告警与审查遥测，且局部 max_rework_rounds 校验前后一致
        from workflow.ext.coding import levels as coding_levels
        coding_levels.validate_code_review_config({"rounds": {"light": 1, "standard": 1}, "max_rework_rounds": {"standard": 3}})
        uid_gate = self.create("--branch", "demo", "--acceptance", "gate run 审查遥测", title="gate run 审查遥测")["id"]
        bid_g = self.review_binding_id(uid_gate, tree)
        g_blk = self.invoke("gate", "run", "backend", tree, "--task", uid_gate,
                            "--review", "blocked", "--reviewer", "host:g1", "--review-of", bid_g)
        self.assertTrue(any("打回已达上限（1/1 轮）" in w for w in g_blk["warnings"]), g_blk["warnings"])

        # 7. 验证 events.jsonl 已记录准确非零 rework_rounds 且不重复计数 rework_limit_reached
        events_path = self.root / ".local/retro/events.jsonl"
        self.assertTrue(events_path.is_file())
        review_events = [
            json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("verdict") in ("pass", "blocked")
        ]
        self.assertEqual(len(review_events), 9)
        self.assertEqual([e.get("rework_rounds") for e in review_events], [1, 1, 1, 0, 1, 2, 2, 2, 1])
        self.assertEqual(sum(1 for e in review_events if e["verdict"] == "blocked"), 5)
        self.assertEqual(sum(1 for e in review_events if e.get("resolved")), 2)
        self.assertEqual(sum(1 for e in review_events if e.get("rework_limit_reached")), 2)





