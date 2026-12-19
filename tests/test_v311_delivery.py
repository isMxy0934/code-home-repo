"""在临时业务仓复现观察期重测、撤销部署与跨仓候选冲突。"""
from pathlib import Path
import subprocess
import time
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from workflow import delivery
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
        self.call("gate", "run", "backend", self.tree, "--review", "pass")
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
        self.call("gate", "run", "admin", b, "--review", "pass")
        self.call("verify", "record", "--task", self.uid, "--case", self.ref, data={"samples": {self.ref: SAMPLE}})
        self.assertIn("missing_cross_repo_case", self.check()["gaps"])
        self.assertIsNone(self.check()["review_digest"])

    def test_recheck_blocks_freeze_before_runner_and_rejects_same_tree_overlap(self):
        tree = self.gate_fixture()
        self.uid = self.task("--branch", "demo", "--env", "prod")["id"]
        self.call("gate", "run", "backend", tree, "--review", "pass")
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
        self.call("gate", "run", "backend", tree, "--review", "pass")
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
