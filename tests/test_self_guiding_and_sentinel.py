"""Phase 1 契约单测：自导航诊断契约、prod 隐性锁拆分与遥测去噪。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from test_workflow_cli import CLI, SAMPLE, ROOT  # noqa: E402


class SelfGuidingContractTests(CLI):
    def test_task_check_missing_evidence_diagnoses_mismatched_dimensions_and_repo_paths(self):
        ref = self.case()
        uid = self.gated_task(ref)
        # 在 local / acceptance_rev=2 下登记 pass 验证摘要
        v1 = self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        self.assertEqual(v1["status"], "pass")
        # 切换 env=sat 并调整验收文案，使 task.env 与 task.acceptance_rev 同时变化，且不锁定 production_observation
        t_cur = self.call("task", "show", uid)
        adv = self.call("task", "advance", uid, "--rev", t_cur["rev"], "--env", "sat", "--acceptance", "补充 sat 验收要求")
        self.assertIn("acceptance_rev", adv["invalidated"])
        self.assertEqual(adv["env"], "sat")
        # task check 应直接返回最近 pass VER 的精确不匹配维度与 repo_paths
        chk = self.call("task", "check", uid, code=4)
        self.assertIn(ref + ":missing_evidence", chk["gaps"])
        self.assertIn("backend", chk["repo_paths"])
        self.assertTrue(chk["diagnostics"])
        diag = next(d for d in chk["diagnostics"] if d["gap"] == ref + ":missing_evidence")
        self.assertEqual(diag["nearest"]["id"], v1["id"])
        self.assertEqual(diag["mismatched_fields"], ["env", "acceptance_rev"])
        self.assertEqual(diag["expected"]["env"], "sat")
        self.assertEqual(diag["actual"]["env"], "local")
        self.assertTrue(any(a["action"] == "record_verify" for a in chk["next_actions"]))

    def test_supersedes_idea_promote_and_plan_archive_return_structured_guidance(self):
        ref = self.case()
        uid = self.gated_task(ref)
        v1 = self.call("verify", "record", "--task", uid, "--case", ref, data={"samples": {ref: SAMPLE}})
        t_cur = self.call("task", "show", uid)
        self.call("task", "advance", uid, "--rev", t_cur["rev"], "--env", "sat", "--acceptance", "补充 sat 验收要求")
        # 1. verify record --supersedes 跨 env / acceptance_rev 报错列出差异字段与替代动作
        err_sup = self.invoke("verify", "record", "--task", uid, "--case", ref, "--supersedes", v1["id"],
                              data={"samples": {ref: SAMPLE}}, code=2, error="INVALID_INPUT")
        self.assertIn("env", err_sup["error"]["mismatched_fields"])
        self.assertIn("acceptance_rev", err_sup["error"]["mismatched_fields"])
        self.assertTrue(err_sup["error"]["next_actions"])
        self.assertIn("acceptance_rev", err_sup["error"]["message"])

        # 2. idea promote 未关联 plan 时给出 idea archive 替代命令
        idea = self.call("idea", "create", "--repo", "backend", "--title", "并入已有方案的想法", data={"body": "说明"})
        plan = self.call("plan", "create", "--repo", "backend", "--title", "独立方案", data={"body": "方案正文"})
        err_idea = self.invoke("idea", "promote", idea["id"], "--rev", 1, "--plan", plan["id"],
                               code=2, error="INVALID_INPUT")
        self.assertIn("idea archive", err_idea["error"]["message"])
        self.assertEqual(err_idea["error"]["next_actions"][0]["action"], "idea_archive")
        self.assertIn(idea["id"], err_idea["error"]["next_actions"][0]["cmd"])

        # 3. plan archive 存在未完成关联任务时列出具体阻塞任务与 next_actions
        self.call("plan", "confirm", plan["id"], "--rev", 1)
        linked = self.task("--link", plan["id"], title="阻塞归档任务")
        err_plan = self.invoke("plan", "archive", plan["id"], "--rev", 2, "--reason", "测试归档",
                               code=4, error="INCOMPLETE")
        self.assertIn(linked["id"], err_plan["error"]["message"])
        self.assertEqual(err_plan["error"]["pending_tasks"][0]["id"], linked["id"])
        self.assertTrue(err_plan["error"]["next_actions"])

    def test_env_prod_decoupled_from_production_observation_and_dry_run_side_effects(self):
        uid = self.task("--branch", "demo")["id"]
        # 仅切 --env prod 不应锁死 production_observation，也不应自增 acceptance_rev，并给出清晰 side_effects
        dry_prod = self.invoke("task", "advance", uid, "--rev", 1, "--env", "prod", "--dry-run")
        self.assertEqual(dry_prod["result"]["risk_factors"], [])
        self.assertEqual(dry_prod["result"]["level"], "light")
        self.assertNotIn("invalidated", dry_prod["result"])
        self.assertTrue(any(e["kind"] == "env_prod_no_obs_lock" for e in dry_prod["result"]["side_effects"]))

        applied_prod = self.call("task", "advance", uid, "--rev", 1, "--env", "prod")
        self.assertEqual(applied_prod["risk_factors"], [])
        self.assertEqual(applied_prod["level"], "light")

        # 切到 --stage observing 时，dry-run 与实际执行共用同一套规则并预警不可逆风险锁定
        dry_obs = self.invoke("task", "advance", uid, "--rev", 2, "--stage", "observing", "--dry-run")
        self.assertEqual(dry_obs["result"]["risk_factors"], ["production_observation"])
        self.assertEqual(dry_obs["result"]["level"], "standard")
        self.assertTrue(any(e["kind"] == "risk_locked" and e["irreversible"] for e in dry_obs["result"]["side_effects"]))
        self.assertTrue(any("production_observation" in w for w in dry_obs["warnings"]))

        obs = self.call("task", "advance", uid, "--rev", 2, "--stage", "observing")
        self.assertEqual(obs["risk_factors"], ["production_observation"])
        self.assertEqual(obs["level"], "standard")
        # task check 针对 production_observation 缺口应给出明确 diagnostics，且 missing_production_window 独立推荐绑定用例
        chk = self.call("task", "check", uid, code=4)
        self.assertIn("missing_production_window", chk["gaps"])
        win_diag = next(d for d in chk["diagnostics"] if d["code"] == "missing_production_window")
        self.assertIn("--case", win_diag["next_action"])
        self.assertEqual(win_diag["actual"]["has_window"], False)
        self.assertTrue(any(a["action"] == "bind_production_window_case" for a in chk["next_actions"]))

    def test_task_complete_replay_not_double_counted_in_telemetry(self):
        shutil.copy2(ROOT / "scripts/retro.py", self.scripts)
        t = self.task(kind="review", title="复核去重")["id"]
        self.call("task", "advance", t, "--conclusion", "完成复核", "--rev", 1)
        self.call("task", "complete", t, "--rev", 2, "--key", "idem-complete-1")
        # 相同幂等键重放不应重复写入 events.jsonl
        replayed = self.call("task", "complete", t, "--rev", 2, "--key", "idem-complete-1")
        self.assertTrue(replayed.get("replayed"))
        stats = self.call("retro", "stats", "--days", 14)
        self.assertEqual(stats["completed_tasks"]["total"], 1)
        events = [json.loads(line) for line in (self.root / ".local/retro/events.jsonl").read_text().splitlines() if line]
        complete_events = [e for e in events if e.get("cmd") == "task complete" and e.get("ok")]
        self.assertEqual(len(complete_events), 1)
        self.assertEqual(complete_events[0].get("task_id"), t)


class RetroTelemetryDenoiseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cli = self.home / "scripts/retro.py"
        self.cli.parent.mkdir()
        shutil.copy(ROOT / "scripts/retro.py", self.cli.parent)
        self.events = self.home / ".local/retro/events.jsonl"
        self.events.parent.mkdir(parents=True, exist_ok=True)

    def run_retro(self, *args, env_extra=None):
        env = dict(os.environ)
        env.pop("WF_WORK", None)
        if env_extra:
            env.update(env_extra)
        res = subprocess.run([sys.executable, "-B", str(self.cli), *args], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip()

    def test_legacy_noise_gate_split_dedup_and_no_auto_p0_sentinel(self):
        now = datetime.now(timezone.utc)
        rows = [
            # 历史未带 status/verify_status/task_id/gaps/reason 的 verify record INCOMPLETE 自动过滤
            json.dumps(dict(at=(now - timedelta(minutes=30)).isoformat(), work="demo", cmd="verify record", ok=False, error="INCOMPLETE", duration_ms=12)),
            # 真正验收失败带 verify_status=fail 保留
            json.dumps(dict(at=(now - timedelta(minutes=29)).isoformat(), work="demo", cmd="verify record", ok=False, error="INCOMPLETE", verify_status="fail", task_id="TASK-aaaaaaaaaaaa", duration_ms=18)),
            # gate run 工具不可用（UNAVAILABLE）与参数错误（INVALID_INPUT）不污染 gate_runs 通过率与均耗时
            json.dumps(dict(at=(now - timedelta(minutes=28)).isoformat(), work="demo", cmd="gate run", ok=False, error="UNAVAILABLE", repo="backend", duration_ms=15)),
            json.dumps(dict(at=(now - timedelta(minutes=27)).isoformat(), work="demo", cmd="gate run", ok=False, error="INVALID_INPUT", repo="backend", duration_ms=10)),
            json.dumps(dict(at=(now - timedelta(minutes=25)).isoformat(), work="demo", cmd="gate run", ok=True, repo="backend", duration_ms=200000)),
            # 5 秒内同 rev task complete 重放双计去重
            json.dumps(dict(at=(now - timedelta(seconds=20)).isoformat(), work="demo", task_id="TASK-cccccccccccc", cmd="task complete", ok=True, level="light", task_type="delivery", rev=8)),
            json.dumps(dict(at=(now - timedelta(seconds=19)).isoformat(), work="demo", task_id="TASK-cccccccccccc", cmd="task complete", ok=True, level="light", task_type="delivery", rev=8)),
        ]
        self.events.write_text("\n".join(rows) + "\n", encoding="utf-8")

        st = json.loads(self.run_retro("stats", "--days", "14", "--work", "demo"))
        self.assertNotIn("alerts", st)
        self.assertEqual(st["completed_tasks"]["total"], 1)
        self.assertEqual(st["gate_runs"]["total"], 1)
        self.assertEqual(st["gate_runs"]["tool_unavailable"], 2)
        self.assertEqual(st["gate_runs"]["pass_rate"], 1.0)
        self.assertEqual(st["gate_runs"]["avg_success_duration_s"], 200.0)

        # retro remind 在待审会话数 < 10 时严格静默，绝不输出自动 P0 拖累红灯或写入 alert-state.json
        self.assertEqual(self.run_retro("remind", env_extra={"WF_WORK": "demo"}), "")
        self.assertFalse((self.home / ".local/retro/alert-state.json").exists())


if __name__ == "__main__":
    unittest.main()
