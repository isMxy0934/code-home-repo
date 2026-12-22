"""在临时业务仓复现观察期重测、撤销部署与跨仓候选冲突。"""
from pathlib import Path
import subprocess
import time
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from workflow.ext.coding import delivery
from test_workflow_cli import CLI, SAMPLE


class DeliveryGuards(CLI):
    def observing(self):
        self.tree = self.gate_fixture()
        runner = self.home / "env/demo-backend-core/local/test.sh"
        runner.write_text(runner.read_text() + 'test ! -f ../fail-gate\n')
        plan = self.call("plan", "create", "--repo", "backend", "--title", "上线",
                         data={"body": "观察 24h"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        self.ref = self.case(hours=24)
        self.uid = self.task("--branch", "demo", "--env", "prod", "--link", self.ref, "--link", plan)["id"]
        self.call("gate", "run", "backend", self.tree, *self.review_flags(self.uid, self.tree))
        return self.advance("observing", "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-1")

    def advance(self, stage, *extra):
        rev = self.call("task", "show", self.uid)["rev"]
        return self.call("task", "advance", self.uid, "--rev", rev, "--stage", stage, *extra)

    def observe(self, day):
        start = f"2026-01-{day:02d}T00:00:00Z"
        sample = {**SAMPLE, "deployed": start, "from": start, "to": f"2026-01-{day+1:02d}T00:00:00Z"}
        self.call("verify", "record", "--task", self.uid, "--case", self.ref, data={"samples": {self.ref: sample}})

    def check(self):
        return self.call("task", "check", self.uid, code=4)

    def test_same_sha_withdrawal_invalidates_window_and_requires_redeployment(self):
        prev = self.observing()
        self.observe(1)
        self.assertIn("deployment_mismatch", self.check()["gaps"])
        self.advance("verifying")
        back = self.advance("observing")
        self.assertEqual(prev["candidate"], back["candidate"])
        self.assertGreater(back["acceptance_rev"], prev["acceptance_rev"])
        self.observe(5)
        self.assertIn("missing_deployment", self.check()["gaps"])
        self.assertIsNone(self.check()["review_digest"])
        self.advance("observing", "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-2")
        self.assertIn(self.ref + ":missing_evidence", self.check()["gaps"])

    def test_observing_failed_rerun_blocks_until_success(self):
        self.observing()
        self.observe(5)
        before = self.check()["review_digest"]
        self.assertTrue(before)
        fail = self.root / "fail-gate"
        fail.touch()
        gate = ("gate", "run", "backend", self.tree)
        self.call(*gate, code=4)
        self.assertIn("backend:failed_gate", self.check()["gaps"])
        self.assertIsNone(self.check()["review_digest"])
        self.assertIsNone(self.call("task", "context", self.uid)["check"]["review_digest"])
        rev = self.call("task", "show", self.uid)["rev"]
        self.call("task", "advance", self.uid, "--rev", rev, "--deployed-at", "2026-01-06T00:00:00Z",
                  "--deploy-source", "ci-2", code=4)
        fail.unlink()
        self.call(*gate)
        after = self.check()
        self.assertEqual(after["gaps"], [self.ref + ":needs_confirmation"])
        self.assertNotEqual(before, after["review_digest"])

    def test_cross_repo_requires_joint_case_and_rejects_concurrent_reset(self):
        a = self.gate_fixture()
        b = self.gate_fixture("admin")
        self.ref = self.case()
        self.uid = self.task("--repo", "admin", "--link", self.ref, "--branch", "demo")["id"]
        snap = self.call("task", "show", self.uid)
        self.call("gate", "run", "backend", a)
        first = self.call("task", "show", self.uid)
        self.assertTrue(delivery._can_merge_concurrent(first, snap, "admin", "demo", None, True))
        reset = self.call("task", "advance", self.uid, "--rev", first["rev"], "--candidate", "manual")
        self.assertFalse(delivery._can_merge_concurrent(reset, first, "admin", "demo", None, True))
        self.call("gate", "run", "backend", a)
        self.call("gate", "run", "admin", b, *self.review_flags(self.uid, f"backend={a}", f"admin={b}"))
        self.call("verify", "record", "--task", self.uid, "--case", self.ref, data={"samples": {self.ref: SAMPLE}})
        self.assertIn("missing_cross_repo_case", self.check()["gaps"])
        self.assertIsNone(self.check()["review_digest"])

    def test_recheck_blocks_freeze_before_runner_and_rejects_same_tree_overlap(self):
        tree = self.gate_fixture()
        self.uid = self.task("--branch", "demo", "--env", "prod")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(self.uid, tree))
        # 只在隔离副本里让第二次门禁在删除旧回执前停住。
        gate = self.scripts / "gate.py"
        original = gate.read_text()
        gate.write_text("""import sys, time
from pathlib import Path
if sys.argv[1] == 'run':
    Path('entered').touch()
    while not Path('release').exists():
        time.sleep(.02)
""" + original)
        cmd = ("gate", "run", "backend", tree)
        proc = subprocess.Popen([self.root / "wf", *cmd], cwd=self.root, env=self.env, stdout=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while not (self.root / "entered").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((self.root / "entered").exists())
            current = self.call("task", "show", self.uid)
            self.assertEqual(current["gate_rechecks"]["backend"]["status"], "pending")
            self.call("task", "advance", self.uid, "--rev", current["rev"], "--stage", "observing",
                      "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci", code=4)
            self.call(*cmd, code=3, error="CONFLICT")
        finally:
            (self.root / "release").touch()
            output, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, output)
        self.assertNotIn("gate_rechecks", self.call("task", "show", self.uid))

    def test_corrupted_deployment_timestamp_reports_gap_instead_of_crashing(self):
        self.observing()
        self.observe(5)
        path = self.home / "tasks" / (self.uid + ".md")
        raw = path.read_text(encoding="utf-8")
        path.write_text(raw.replace("2026-01-05T00:00:00+00:00", "not-a-timestamp"), encoding="utf-8")
        chk = self.check()
        self.assertIn("invalid_deployment_proof", chk["gaps"])
        self.assertIsNone(chk["review_digest"])

    def test_sat_deployment_blocked_and_deploy_dry_run_succeeds(self):
        tree = self.gate_fixture()
        tid = self.task("--branch", "demo", "--env", "sat", "--level", "standard")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(tid, tree))
        rev = self.call("task", "show", tid)["rev"]
        # sat 环境禁止固定生产部署凭据
        self.call("task", "advance", tid, "--rev", rev, "--stage", "observing",
                  "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-sat",
                  code=2, error="INVALID_STATE")
        # 切换至 prod 后，--deployed-at --dry-run 应正常预览而不误报 stale_gate
        preview = self.invoke("task", "advance", tid, "--rev", rev, "--env", "prod", "--stage", "observing",
                              "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-prod", "--dry-run")
        self.assertEqual(preview["result"]["deployment"]["source"], "ci-prod")
        self.assertTrue(preview["warnings"])
        # 实际固定部署后再切换回 sat，必须清除 deployment
        self.call("task", "advance", tid, "--rev", rev, "--env", "prod", "--stage", "observing",
                  "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-prod")
        rev2 = self.call("task", "show", tid)["rev"]
        switched = self.call("task", "advance", tid, "--rev", rev2, "--env", "sat")
        self.assertIsNone(switched.get("deployment"))

    def _set_rounds(self, **rounds):
        wf_file = self.home / "config/workflow.json"
        if not rounds:
            wf_file.unlink(missing_ok=True)
            return
        wf_file.write_text(__import__("json").dumps({
            "schema": 1,
            "task_types": {"delivery": {"guard_config": {"code_review": {"rounds": rounds}}}},
        }), encoding="utf-8")

    def test_deploy_upgrade_frozen_threshold_legacy_and_signoff_g03_g04_g05(self):
        import json
        import shutil
        self._set_rounds(standard=2)
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "升级观察方案", data={"body": "方案"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        ref = self.case(hours=24)

        # G03: light 任务 1 轮通过后转 prod/observing 升级为 standard(2) -> 不能凭 1 轮直接固定部署
        tid = self.task("--branch", "demo", "--link", plan, "--link", ref)["id"]
        self.call("gate", "run", "backend", tree, "--task", tid)
        bid_light = self.review_binding_id(tid)
        self.call("task", "advance", tid, "--rev", 2, "--review", "pass",
                  "--reviewer", "host:a", "--review-of", bid_light)
        self.call("task", "advance", tid, "--rev", 3, "--env", "prod", "--stage", "observing",
                  "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-1", code=4)
        # 先显式切 prod/observing 升级为 standard，再完成 2 轮独立审查并固定部署（review_schema=2, required=2）
        self.call("task", "advance", tid, "--rev", 3, "--env", "prod", "--stage", "observing")
        bid_std = self.review_binding_id(tid)
        self.assertNotEqual(bid_light, bid_std)
        self.call("task", "advance", tid, "--rev", 4, "--review", "pass", "--reviewer", "host:a", "--review-of", bid_std)
        self.call("task", "advance", tid, "--rev", 5, "--review", "pass", "--reviewer", "host:b", "--review-of", bid_std)
        obs = self.call("task", "advance", tid, "--rev", 6, "--deployed-at", "2026-01-05T00:00:00Z",
                        "--deploy-source", "ci-1", "--deploy-version", "merge-001", "--deploy-note", "PR merge")
        self.assertEqual(obs["deployment"]["review_schema"], 2)
        self.assertEqual(obs["deployment"]["code_review"]["required"], 2)

        # G03 + G05: 冻结后把 standard 提到 3 -> 已冻结部署仍按冻结标准 (2) 有效（删工作树亦有效），但新 gate push 仍按 3 拦截
        self._set_rounds(standard=3)
        push_err = self.invoke("gate", "push", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertIn("2/3", push_err["error"]["message"])
        shutil.rmtree(tree)
        chk_frozen = self.call("task", "check", tid, code=4)
        self.assertNotIn("invalid_deployment_proof", chk_frozen["gaps"])
        self.assertNotIn("missing_code_review", chk_frozen["gaps"])
        self.assertTrue(chk_frozen["code_review"]["ready"])
        # 同快照新增阻塞立即阻断；新独立审查者复核解除后恢复有效
        self.call("task", "advance", tid, "--rev", obs["rev"], "--review", "blocked",
                  "--reviewer", "host:c", "--review-of", bid_std)
        self.assertIn("blocked_code_review", self.call("task", "check", tid, code=4)["gaps"])
        self.call("task", "advance", tid, "--rev", obs["rev"] + 1, "--review", "pass",
                  "--reviewer", "host:d", "--review-of", bid_std,
                  "--resolve-review", "host:c", "--decision", "确认误报")
        chk_recovered = self.call("task", "check", tid, code=4)
        self.assertNotIn("blocked_code_review", chk_recovered["gaps"])
        self.assertNotIn("invalid_deployment_proof", chk_recovered["gaps"])
        self.assertTrue(chk_recovered["code_review"]["ready"])

        # G05: 活跃未冻结任务在 standard=2 签收后，提高门槛到 3 -> 缺 1 轮且 review_digest 变为 None
        self._set_rounds(standard=2)
        tree2 = self.gate_fixture("admin", "g05")
        c_adm = self.call("case", "create", "--repo", "admin", "--title", "Admin 检查",
                          data={"body": "检查", "rules": {"runner": "checklist-v1"}})["id"]
        self.call("case", "publish", c_adm, "--rev", 1)
        adm_ref = c_adm + "@1"
        p_adm = self.call("plan", "create", "--repo", "admin", "--title", "Admin 方案", data={"body": "方案"})["id"]
        self.call("plan", "confirm", p_adm, "--rev", 1)
        t2 = self.call("task", "create", "--repo", "admin", "--title", "签收门槛测试", "--branch", "g05",
                       "--risk", "auth", "--acceptance", "通过检查", "--link", p_adm, "--link", adm_ref)["id"]
        self.call("gate", "run", "admin", tree2, "--task", t2)
        bid_t2 = self.review_binding_id(t2)
        self.call("task", "advance", t2, "--rev", 2, "--review", "pass", "--reviewer", "host:a", "--review-of", bid_t2)
        self.call("task", "advance", t2, "--rev", 3, "--review", "pass", "--reviewer", "host:b", "--review-of", bid_t2)
        self.call("verify", "record", "--task", t2, "--case", adm_ref, data={"samples": {adm_ref: {"status": "pass"}}})
        chk_sign = self.call("task", "check", t2, code=4)
        self.assertTrue(chk_sign["review_digest"])
        review_file = self.home / "config/reviews" / (t2 + ".json")
        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text(json.dumps({"digest": chk_sign["review_digest"]}), encoding="utf-8")
        self.assertTrue(self.call("task", "check", t2)["ready"])
        # 提高门槛到 3 -> 立即变为 missing_code_review 且不再返回可放行 review_digest
        self._set_rounds(standard=3)
        chk_raised = self.call("task", "check", t2, code=4)
        self.assertIn("missing_code_review", chk_raised["gaps"])
        self.assertIsNone(chk_raised["review_digest"])

        # G04: 历史数据兼容与损坏防御（旧活动 pass 计 0、旧 blocked 可用 legacy-blocked 复核、旧冻结部署只读复用、损坏新格式拒降级）
        from workflow import store as wf_store
        self._set_rounds(standard=1)
        t2_path = self.home / "tasks" / (t2 + ".md")
        t2_doc = wf_store.parse(t2_path.read_text(encoding="utf-8"), "task", t2)
        legacy_pass = {
            "verdict": "pass", "repos": ["admin"],
            "commits": t2_doc["commits"], "baselines": t2_doc["baselines"], "scope": t2_doc["policies"],
        }
        # 1) 旧活动 pass 计 0 轮，需补审（不清空已有 gate）
        t2_doc["code_review"] = legacy_pass
        t2_path.write_text(wf_store.render(t2_doc), encoding="utf-8")
        self.call("index", "rebuild")
        chk_lpass = self.call("task", "check", t2, code=4)
        self.assertEqual(chk_lpass["code_review"]["passed"], 0)
        self.assertIn("missing_code_review", chk_lpass["gaps"])
        self.assertNotIn("admin:missing_gate", chk_lpass["gaps"])
        # 2) 同版旧 blocked 继续阻塞；普通 pass 不消除，须 --resolve-review legacy-blocked 复核
        t2_doc["code_review"] = dict(legacy_pass, verdict="blocked")
        t2_path.write_text(wf_store.render(t2_doc), encoding="utf-8")
        self.call("index", "rebuild")
        self.assertIn("blocked_code_review", self.call("task", "check", t2, code=4)["gaps"])
        cur_rev = self.call("task", "show", t2)["rev"]
        self.call("task", "advance", t2, "--rev", cur_rev, "--review", "pass",
                  "--reviewer", "host:x", "--review-of", bid_t2)
        self.assertIn("blocked_code_review", self.call("task", "check", t2, code=4)["gaps"])
        self.call("task", "advance", t2, "--rev", cur_rev + 1, "--review", "pass",
                  "--reviewer", "host:y", "--review-of", bid_t2,
                  "--resolve-review", "legacy-blocked", "--decision", "旧版误报已核实")
        self.assertTrue(self.call("task", "check", t2, code=4)["code_review"]["ready"])
        # 3) 损坏新格式（如注入顶层 verdict="pass"）-> invalid_code_review，绝不放行
        t2_corrupt = wf_store.parse(t2_path.read_text(encoding="utf-8"), "task", t2)
        t2_corrupt["code_review"]["verdict"] = "pass"
        t2_path.write_text(wf_store.render(t2_corrupt), encoding="utf-8")
        self.call("index", "rebuild")
        self.assertIn("invalid_code_review", self.call("task", "check", t2, code=4)["gaps"])
        # 4) 已有效冻结、无 review_schema 的旧部署仅原部署有效；损坏旧部署报 invalid_deployment_proof
        obs_path = self.home / "tasks" / (tid + ".md")
        obs_doc = wf_store.parse(obs_path.read_text(encoding="utf-8"), "task", tid)
        obs_doc["deployment"].pop("review_schema", None)
        obs_doc["deployment"]["code_review"] = {
            "verdict": "pass", "repos": ["backend"],
            "commits": obs_doc["commits"], "baselines": obs_doc["baselines"], "scope": obs_doc["policies"],
        }
        obs_doc["code_review"] = dict(obs_doc["deployment"]["code_review"])
        obs_path.write_text(wf_store.render(obs_doc), encoding="utf-8")
        self.call("index", "rebuild")
        chk_old_dep = self.call("task", "check", tid, code=4)
        self.assertNotIn("invalid_deployment_proof", chk_old_dep["gaps"])
        self.assertTrue(chk_old_dep["code_review"]["ready"])
        obs_doc["deployment"]["code_review"]["verdict"] = "broken"
        obs_path.write_text(wf_store.render(obs_doc), encoding="utf-8")
        self.call("index", "rebuild")
        self.assertIn("invalid_deployment_proof", self.call("task", "check", tid, code=4)["gaps"])

    def test_p1_03_new_deployment_must_reverify_current_review_rounds(self):
        # P1-03: 原部署按 1 轮完成 -> Work 提到 2 轮 -> 原部署幂等保持有效，但登记新部署必须满足 2 轮！
        self._set_rounds(standard=1)
        tree = self.gate_fixture()
        plan = self.call("plan", "create", "--repo", "backend", "--title", "新部署复验方案", data={"body": "方案"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        ref = self.case(hours=24)
        tid = self.task("--branch", "demo", "--env", "prod", "--link", plan, "--link", ref)["id"]
        self.call("gate", "run", "backend", tree, "--task", tid)
        bid = self.review_binding_id(tid)
        self.call("task", "advance", tid, "--rev", 2, "--review", "pass", "--reviewer", "host:r1", "--review-of", bid)
        obs = self.call("task", "advance", tid, "--rev", 3, "--stage", "observing", "--env", "prod",
                        "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-1",
                        "--deploy-version", "merge-v1", "--deploy-note", "first deploy")
        self.assertEqual(obs["deployment"]["code_review"]["required"], 1)

        # 提高 Work standard 门槛到 2 轮
        self._set_rounds(standard=2)
        # 同一次部署幂等重放仍有效（unchanged）
        same = self.call("task", "advance", tid, "--rev", obs["rev"], "--deployed-at", "2026-01-05T00:00:00Z",
                         "--deploy-source", "ci-1", "--deploy-version", "merge-v1", "--deploy-note", "first deploy")
        self.assertTrue(same.get("unchanged"))
        # 更换部署时间/来源/版本 -> 新部署不得沿用旧 1 轮标准，必须被 INCOMPLETE 拦截！
        err = self.invoke("task", "advance", tid, "--rev", obs["rev"], "--deployed-at", "2026-01-06T00:00:00Z",
                          "--deploy-source", "ci-2", "--deploy-version", "merge-v2", "--deploy-note", "redeploy",
                          code=4, error="INCOMPLETE")
        self.assertIn("1/2", err["error"]["message"])
        # 补齐第 2 位独立审查者后，新部署获准并固化 required=2
        self.call("task", "advance", tid, "--rev", obs["rev"], "--review", "pass", "--reviewer", "host:r2", "--review-of", bid)
        obs2 = self.call("task", "advance", tid, "--rev", obs["rev"] + 1, "--deployed-at", "2026-01-06T00:00:00Z",
                         "--deploy-source", "ci-2", "--deploy-version", "merge-v2", "--deploy-note", "redeploy")
        self.assertEqual(obs2["deployment"]["code_review"]["required"], 2)
        self.assertEqual(obs2["deployment"]["source"], "ci-2")


