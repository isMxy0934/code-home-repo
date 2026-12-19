"""分级交付的公开 CLI 契约，在临时 Git 仓中跑真实门禁。"""
import json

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
        self.assertEqual(current["check"]["gaps"], ["missing_code_review"])
        self.call("gate", "push", "backend", tree, "--dry-run", "--task", uid, code=4)
        args = ("task", "complete", uid, "--rev", 2, "--review", "pass", "--key", "done")
        self.assertEqual(self.call(*args)["status"], "done")
        self.assertTrue(self.call(*args)["replayed"])

    def test_stale_and_failed_rerun_block_completion(self):
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo")["id"]
        args = ("gate", "run", "backend", tree, "--review", "pass")
        self.call(*args)
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.commit(tree, "change")
        self.call("task", "complete", uid, "--rev", 2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid, code=4)["gaps"])
        self.call(*args)
        (tree / "dirty").write_text("unfinished")
        self.call(*args, code=4)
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
        self.call(*args, "--review", "pass")
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["level"], "standard")
        self.assertCountEqual(check["gaps"], ["missing_acceptance", "missing_confirmed_plan", "missing_cases"])

    def test_standard_needs_confirmed_plan_pinned_evidence_and_review(self):
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "方案", data={"body": "业务验收"})["id"]
        ref = self.case()
        uid = self.task("--risk", "performance", "--link", plan, "--link", ref, "--branch", "demo")["id"]
        self.call("gate", "run", "backend", tree, "--review", "pass")
        self.assertIn(ref + ":missing_evidence", self.call("task", "check", uid, code=4)["gaps"])
        self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        self.assertIn(plan + ":unconfirmed_plan", self.call("task", "check", uid, code=4)["gaps"])
        self.call("plan", "confirm", plan, "--rev", 1)
        check = self.call("task", "check", uid, code=4)
        self.assertEqual(check["gaps"], [ref + ":needs_confirmation"])
        review = self.home / "config/reviews" / (uid + ".json")
        review.parent.mkdir()
        review.write_text(json.dumps({"digest": check["review_digest"]}))
        self.assertTrue(self.call("task", "check", uid)["ready"])
        self.call("gate", "run", "backend", tree, "--review", "pass")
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
        self.call("gate", "run", "backend", api, "--review", "pass", code=2, error="INVALID_INPUT")
        self.call("gate", "run", "backend", api)
        self.assertIn("admin:missing_gate", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "run", "admin", ui, "--review", "pass")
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
        reviewed = self.call("task", "advance", uid, "--rev", 1, "--review", "pass",
                             "--tree", f"backend={api}", "--tree", f"admin={ui}")
        self.assertEqual(reviewed["code_review"]["verdict"], "pass")
        self.assertEqual(reviewed["branches"], {"backend": "demo", "admin": "ui"})
        # 并发写冲突必须以最新修订号重读，不能覆盖
        self.call("task", "advance", uid, "--rev", 1, "--next", "stale", code=3, error="CONFLICT")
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
        self.assertEqual(prod["risk_factors"], ["production_observation"])
        self.assertEqual(prod["level"], "standard")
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
        self.call(*args, "blocked")
        self.assertIn("blocked_code_review", self.call("task", "check", uid, code=4)["gaps"])
        self.call("gate", "push", "backend", tree, "--task", uid, "--dry-run", code=4)
        self.call("task", "advance", uid, "--rev", 2, "--review", "pass")
        record = ("verify", "record", "--task", uid, "--case", ref)
        self.call(*record, data={"samples": {ref: dict(SAMPLE, errors=30)}}, code=4)
        self.assertIn(ref + ":fail", self.call("task", "check", uid, code=4)["gaps"])
        self.call("task", "complete", uid, "--rev", 3, code=4)
        self.call(*record, data={"samples": {ref: SAMPLE}})
        self.assertTrue(self.call("task", "check", uid)["ready"])
        preview = self.invoke("task", "complete", uid, "--rev", 3, "--dry-run")
        self.assertTrue(preview["warnings"])
        self.assertEqual(self.call("task", "show", uid)["status"], "verifying")
        self.assertEqual(self.call("task", "complete", uid, "--rev", 3)["status"], "done")

    def test_production_requires_observation_window(self):
        tree = self.gate_fixture()
        uid = self.create("--branch", "demo", "--risk", "production_observation")["id"]
        self.call("gate", "run", "backend", tree, "--review", "pass")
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
        self.assertCountEqual(check["gaps"], ["missing_confirmed_plan", "missing_deployment", ref + ":unknown"])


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
        self.call("task", "advance", unverified, "--rev", 1, "--stage", "verifying")
        self.call("task", "advance", unverified, "--rev", 2, "--stage", "observing",
                  "--deployed-at", "2026-01-01T00:00:00Z", "--deploy-source", "PR#101", code=4)

        # 场景 A：缺少交付部署依据时删工作树 → 仍被 stale_gate 阻塞
        no_dep_tree = self.gate_fixture("admin", "obs-nodep")
        no_dep = self.call("task", "create", "--repo", "admin", "--title", "无部署凭据观察",
                           "--branch", "obs-nodep", "--risk", "production_observation")["id"]
        self.call("gate", "run", "admin", no_dep_tree, "--review", "pass")
        self.call("task", "advance", no_dep, "--rev", 2, "--stage", "observing", "--env", "prod",
                  "--acceptance", "观察 24h")
        shutil.rmtree(no_dep_tree)
        self.assertIn("admin:stale_gate", self.call("task", "check", no_dep, code=4)["gaps"])

        # 场景 B：完成门禁与审查 → 固定部署依据（合并 SHA 异于受测 SHA 须说明）→ 删工作树与本地门禁目录
        uid = self.call("task", "create", "--repo", "backend", "--title", "生产超时 24h 观察",
                        "--branch", "demo", "--risk", "production_observation",
                        "--acceptance", "发布后连续 24h 超时率<2% 且熔断为 0",
                        "--link", plan, "--link", sso, "--link", nbb, "--link", brk)["id"]
        self.call("gate", "run", "backend", tree, "--task", uid, "--review", "pass")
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
        self.call("gate", "run", "backend", tree, "--review", "pass")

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
        self.call("gate", "run", "backend", tree, "--review", "pass")
        self.git(main_tree, "reset", "--hard", "HEAD~1")
        self.git(main_tree, "commit", "--amend", "--allow-empty", "-qm", "rewritten base")
        self.git(main_tree, "push", "-qf", "origin", "main")
        self.git(tree, "fetch", "-q", "origin", "main")
        self.call("gate", "check", "backend", tree, "--task", uid2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid2, code=4)["gaps"])

        # 4. 分支提交 sha 变化 → 仍报 stale_gate
        self.call("gate", "run", "backend", tree, "--review", "pass")
        self.commit(tree, "extra.txt")
        self.call("gate", "check", "backend", tree, "--task", uid2, code=4)
        self.assertIn("backend:stale_gate", self.call("task", "check", uid2, code=4)["gaps"])


