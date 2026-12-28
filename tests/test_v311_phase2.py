"""V3.1.1 Phase 2 回归测试：交付状态机（Review/Gate/Deployment/Verify 解耦与安全并发合并）。"""
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
from test_workflow_cli import CLI  # noqa: E402


class DeliveryStateMachinePhase2Tests(CLI):
    def _commit_change(self, tree, filename, content, msg="change"):
        (tree / filename).write_text(content, encoding="utf-8")
        self.git(tree, "add", filename)
        self.git(tree, "commit", "-qm", msg)
        return self.git(tree, "rev-parse", "HEAD")

    def _pass_gate_and_review(self, tid, alias, tree):
        self.call("gate", "run", alias, tree, "--task", tid)
        t = self.call("task", "show", tid)
        self.call("task", "advance", tid, *self.review_flags(tid, tree), "--tree", tree, "--rev", t["rev"])
        return self.call("task", "show", tid)

    def test_observing_blocked_and_mismatched_review_cannot_bypass_delivery(self):
        """P0: 观察期登记 review blocked 必须阻断；事后用不同 SHA 的 review pass 也不得绕过。"""
        tree = self.gate_fixture("backend", "obs-block")
        t = self.task("--branch", "obs-block", "--env", "prod", "--risk", "production_observation")
        tid = t["id"]
        t = self._pass_gate_and_review(tid, "backend", tree)
        self.call("task", "advance", tid, "--stage", "observing", "--env", "prod",
                  "--deployed-at", "2026-12-17T06:00:00Z", "--deploy-source", "circleci:1",
                  "--deploy-version", "merge-sha-001", "--deploy-note", "PR #1 merge", "--rev", t["rev"])
        # 事后登记 review blocked 必须阻断
        t = self.call("task", "show", tid)
        self.call("task", "advance", tid, *self.review_flags(tid, tree, reviewer="host:rev-b", verdict="blocked"),
                  "--tree", tree, "--rev", t["rev"])
        chk = self.call("task", "check", tid, code=4)
        self.assertIn("blocked_code_review", chk["gaps"])
        # 存在阻塞审查时也不能刷新部署
        t = self.call("task", "show", tid)
        self.invoke("task", "advance", tid, "--deployed-at", "2026-12-17T07:00:00Z",
                    "--deploy-source", "circleci:2", "--deploy-version", "merge-sha-001",
                    "--deploy-note", "retry", "--rev", t["rev"], code=4, error="INCOMPLETE")
        # 提交新 SHA 后对其登记 review pass（与 dep.tested_commits 不匹配），绝不能借此解阻旧部署！
        self._commit_change(tree, "other.txt", "x", "other")
        t = self.call("task", "show", tid)
        self.call("task", "advance", tid, *self.review_flags(tid, tree, reviewer="host:rev-c"),
                  "--tree", tree, "--rev", t["rev"])
        chk2 = self.call("task", "check", tid, code=4)
        self.assertIn("invalid_deployment_proof", chk2["gaps"])

    def test_parallel_review_and_gate_merge_safely_while_conflicting_changes_fail(self):
        """P1: Gate 执行期间并发登记独立审查可安全合并；并发取消、退回开发或带 --review 时其他仓变动均报 CONFLICT。"""
        from workflow import core
        from workflow.ext.coding import delivery
        from workflow.workspace import Workspace

        tree = self.gate_fixture("backend", "par-merge")
        t = self.task("--branch", "par-merge")
        tid = t["id"]
        sha = self.git(tree, "rev-parse", "HEAD")
        base = self.git(tree, "rev-parse", "refs/remotes/origin/main")

        task_before_gate = self.call("task", "show", tid)
        self.call("task", "advance", tid, *self.review_flags(tid, tree), "--tree", tree, "--rev", task_before_gate["rev"])
        self.assertEqual(self.call("task", "show", tid)["rev"], task_before_gate["rev"] + 1)

        with patch.object(core, "ROOT", self.root), \
             patch.object(delivery, "ROOT", self.root), \
             patch("workflow.workspace.ROOT", self.root), \
             patch("workflow.store.ROOT", self.root):
            ws = Workspace()
            work = ws.works["demo"]
            repo = ws.repo("backend", work)
            policy = core.digest(delivery.levels.paths(work, "backend"))
            pin = dict(sha=sha, base=base, policy=policy)
            res = dict(sha=sha, passed={"unit": 1, "it": 1}, time="2026-12-17T10:00:00Z")
            delivery.attach(work, task_before_gate, repo, "par-merge", str(tree), pin, res, review=None)

        after = self.call("task", "show", tid)
        self.assertEqual(after["code_review"]["reviews"][0]["verdict"], "pass")
        self.assertIn("backend", after["gates"])

        # 反例 1：并发取消任务后，attach 必须报 CONFLICT
        t2 = self.task("--branch", "par-merge", title="并发取消测试")
        snap2 = self.call("task", "show", t2["id"])
        self.call("task", "cancel", t2["id"], "--reason", "放弃", "--rev", snap2["rev"])
        # 反例 2：带 --review pass 的 gate 与并发风险升级冲突，必须报 CONFLICT
        t3 = self.task("--branch", "par-merge", title="并发带审冲突测试")
        snap3 = self.call("task", "show", t3["id"])
        self.call("task", "advance", t3["id"], "--risk", "auth", "--rev", snap3["rev"])
        with patch.object(core, "ROOT", self.root), \
             patch.object(delivery, "ROOT", self.root), \
             patch("workflow.workspace.ROOT", self.root), \
             patch("workflow.store.ROOT", self.root):
            ws = Workspace()
            work = ws.works["demo"]
            repo = ws.repo("backend", work)
            pin2 = dict(sha=sha, base=base, policy=core.digest(delivery.levels.paths(work, "backend")))
            res2 = dict(sha=sha, passed={"unit": 1, "it": 1}, time="2026-12-17T10:01:00Z")
            with self.assertRaises(core.Error) as exc:
                delivery.attach(work, snap2, repo, "par-merge", str(tree), pin2, res2, review=None)
            self.assertEqual(exc.exception.code, "CONFLICT")
            with self.assertRaises(core.Error) as exc2:
                delivery.attach(work, snap3, repo, "par-merge", str(tree), pin2, res2, review="pass",
                                reviewer_id="host:rev-a", review_of="dummy-bid")
            self.assertEqual(exc2.exception.code, "CONFLICT")

    def test_cross_repo_pre_review_preserved_across_two_repo_gates(self):
        """P1: 两仓同时换版，先对新版本 (B2, A2) 盲审，第一仓跑门禁时不得清空该审查。"""
        b_tree = self.gate_fixture("backend", "xrepo-v1")
        a_tree = self.gate_fixture("admin", "xrepo-v1")
        t = self.call("task", "create", "--repo", "backend", "--repo", "admin",
                      "--title", "跨仓升级", "--type", "delivery", "--acceptance", "跨仓兼容")
        tid = t["id"]
        self.call("gate", "run", "backend", b_tree, "--task", tid)
        self.call("gate", "run", "admin", a_tree, "--task", tid)
        b2 = self._commit_change(b_tree, "b2.txt", "v2", "b2")
        a2 = self._commit_change(a_tree, "a2.txt", "v2", "a2")
        cur = self.call("task", "show", tid)
        self.call("task", "advance", tid, *self.review_flags(tid, f"backend={b_tree}", f"admin={a_tree}"),
                  "--tree", f"backend={b_tree}", "--tree", f"admin={a_tree}", "--rev", cur["rev"])
        self.call("gate", "run", "backend", b_tree, "--task", tid)
        mid = self.call("task", "show", tid)
        self.assertIsNotNone(mid.get("code_review"))
        self.assertEqual(mid["code_review"]["commits"], {"backend": b2, "admin": a2})
        self.assertIn("missing_code_review", self.call("task", "check", tid, code=4)["gaps"])
        self.call("gate", "run", "admin", a_tree, "--task", tid)
        chk = self.call("task", "check", tid, code=4)
        self.assertNotIn("missing_code_review", chk["gaps"])
        self.assertNotIn("backend:stale_gate", chk["gaps"])
        self.assertNotIn("admin:stale_gate", chk["gaps"])

    def test_return_from_observing_to_implementing_or_verifying_restores_tested_candidate(self):
        """P1: 从 observing 退回 implementing 或 verifying 均必须撤销 deployment 并从 commits 恢复受测 candidate。"""
        tree = self.gate_fixture("backend", "ret-impl")
        tested_sha = self.git(tree, "rev-parse", "HEAD")
        for idx, target_stage in enumerate(("implementing", "verifying")):
            t = self.task("--branch", "ret-impl", "--env", "prod", "--risk", "production_observation", title=f"退回阶段测试-{idx}")
            tid = t["id"]
            t = self._pass_gate_and_review(tid, "backend", tree)
            self.call("task", "advance", tid, "--stage", "observing", "--env", "prod",
                      "--deployed-at", "2026-12-17T06:00:00Z", "--deploy-source", "circleci:1",
                      "--deploy-version", f"prod-merge-{idx}", "--deploy-note", "merge commit", "--rev", t["rev"])
            obs = self.call("task", "show", tid)
            self.assertEqual(obs["candidate"], f"prod-merge-{idx}")
            self.call("task", "advance", tid, "--stage", target_stage, "--rev", obs["rev"])
            back = self.call("task", "show", tid)
            self.assertIsNone(back.get("deployment"))
            self.assertEqual(back["candidate"], tested_sha)
            self.call("task", "cancel", tid, "--reason", "测试结束", "--rev", back["rev"])

    def test_observing_same_sha_gate_rerun_preserves_proof_only_when_scope_unchanged(self):
        """P1: 观察期对同 SHA 同基线同策略重跑门禁保留凭据；换 SHA 或换基线则清除旧部署凭据。"""
        tree = self.gate_fixture("backend", "obs-rerun")
        t = self.task("--branch", "obs-rerun", "--env", "prod", "--risk", "production_observation")
        tid = t["id"]
        t = self._pass_gate_and_review(tid, "backend", tree)
        self.call("task", "advance", tid, "--stage", "observing", "--env", "prod",
                  "--deployed-at", "2026-12-17T06:00:00Z", "--deploy-source", "circleci:1",
                  "--deploy-version", "prod-merge-888", "--deploy-note", "merge commit", "--rev", t["rev"])
        before = self.call("task", "show", tid)
        # 同 SHA 同基线同策略重跑门禁
        self.call("gate", "run", "backend", tree, "--task", tid)
        after = self.call("task", "show", tid)
        self.assertEqual(after["candidate"], "prod-merge-888")
        self.assertEqual(after["acceptance_rev"], before["acceptance_rev"])
        chk = self.call("task", "check", tid, code=4)
        self.assertNotIn("invalid_deployment_proof", chk["gaps"])
        self.assertNotIn("backend:stale_gate", chk["gaps"])
        # 提交新 SHA 后重跑门禁必须失效旧部署并更新 candidate
        new_sha = self._commit_change(tree, "hotfix.txt", "v2", "hotfix")
        self.call("gate", "run", "backend", tree, "--task", tid)
        changed = self.call("task", "show", tid)
        self.assertIsNone(changed.get("deployment"))
        self.assertEqual(changed["candidate"], new_sha)
