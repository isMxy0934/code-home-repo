"""Phase 2 契约单测：三级按需护栏（rounds.light=0）、砍默认签收与 env 误伤、lightTestPhases 与 context 体积上限。"""
import json
import shutil
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from test_workflow_cli import CLI, SAMPLE, ROOT  # noqa: E402


class FastTrackAndSlimmingTests(CLI):
    def test_light_skips_blind_review_by_default_but_blocks_on_explicit_blocked_and_standard(self):
        tree = self.gate_fixture()
        uid = self.task("--branch", "demo")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid)
        chk = self.call("task", "check", uid)
        self.assertTrue(chk["ready"])
        self.assertEqual(chk["gaps"], [])
        self.assertEqual(chk["code_review"]["required"], 0)
        self.assertNotIn("review_digest", chk["requirements"])

        # 若对 light 显式发起盲审并判 blocked，仍严格拦截结案；仅改 --acceptance 文本绝不可绕过同提交 blocked！
        bid = self.review_binding_id(uid)
        self.call("task", "advance", uid, "--rev", 2, "--review", "blocked",
                  "--reviewer", "host:opt-rev", "--review-of", bid)
        chk_blk = self.call("task", "check", uid, code=4)
        self.assertIn("blocked_code_review", chk_blk["gaps"])
        self.call("task", "advance", uid, "--rev", 3, "--acceptance", "微调验收措辞但代码未变")
        chk_blk2 = self.call("task", "check", uid, code=4)
        self.assertIn("blocked_code_review", chk_blk2["gaps"])
        self.call("task", "complete", uid, "--rev", 4, code=4)

        # standard 任务仍强制独立盲审（rounds.standard >= 1）
        std = self.task("--branch", "demo", "--level", "standard", title="标准级强制盲审")["id"]
        self.call("gate", "run", "backend", tree, "--task", std)
        chk_std = self.call("task", "check", std, code=4)
        self.assertIn("missing_code_review", chk_std["gaps"])
        self.assertEqual(chk_std["code_review"]["required"], 1)

    def test_coding_default_no_signoff_file_and_env_switch_preserves_acceptance_rev(self):
        ref = self.case()
        uid = self.gated_task(ref)
        # 在 env=sat 下先登记 pass VER（此时 task.env=local, acceptance_rev=2）
        ver = self.call("verify", "record", "--task", uid, "--env", "sat", "--case", ref,
                        data={"samples": {ref: SAMPLE}})
        self.assertEqual(ver["status"], "pass")
        before = self.call("task", "show", uid)
        # 切换 task.env -> sat 不再递增 acceptance_rev，已有 sat pass VER 立即匹配且无需落盘 signoff 文件
        after = self.call("task", "advance", uid, "--rev", before["rev"], "--env", "sat")
        self.assertEqual(after["acceptance_rev"], before["acceptance_rev"])
        chk = self.call("task", "check", uid)
        self.assertTrue(chk["ready"])
        self.assertEqual(chk["gaps"], [])
        self.assertIsNone(chk["review_digest"])
        self.assertEqual(chk["evidence"][ref], ver["id"])
        self.assertEqual(self.call("task", "complete", uid, "--rev", after["rev"])["status"], "done")

    def test_light_unit_only_gate_tier_passes_for_light_and_invalidates_on_standard(self):
        tree = self.gate_fixture()
        # 为 demo/backend 配置 testPhases=["unit","it"] 与 lightTestPhases=["unit"]
        repos_path = self.home / "config/repos.json"
        repos_cfg = json.loads(repos_path.read_text(encoding="utf-8"))
        for r in repos_cfg["repos"]:
            if r["alias"] == "backend":
                r["testPhases"] = ["unit", "it"]
                r["lightTestPhases"] = ["unit"]
        repos_path.write_text(json.dumps(repos_cfg, ensure_ascii=False), encoding="utf-8")
        runner = self.home / "env/demo-backend-core/local/test.sh"
        runner.write_text("""#!/bin/sh
set -e
if [ "$1" = "--unit-only" ]; then
  echo '{"unit": 5}' > "$HOME_TEST_RESULTS"
else
  echo '{"unit": 5}' > "$HOME_TEST_RESULTS"
  echo '{"it": 2}' >> "$HOME_TEST_RESULTS"
fi
""", encoding="utf-8")
        runner.chmod(0o755)

        uid = self.task("--branch", "demo")["id"]
        # light 允许 --unit-only 快速门禁并直接就绪
        res = self.call("gate", "run", "backend", tree, "--task", uid, "--unit-only")
        self.assertEqual(res["passed"], {"unit": 5})
        self.assertTrue(self.call("task", "check", uid)["ready"])

        # 一旦任务升级为 standard，轻量收据在真实 check、--dry-run 结案与单命令 observing/prod 均自动失效并被拒绝
        self.call("task", "advance", uid, "--rev", 2, "--risk", "auth")
        chk_up = self.call("task", "check", uid, code=4)
        self.assertIn("backend:stale_gate", chk_up["gaps"])
        self.call("task", "complete", uid, "--rev", 3, "--dry-run", code=4)
        self.call("gate", "run", "backend", tree, "--task", uid, "--unit-only", code=4)
        # 单命令从 light 切 observing/prod 固定部署也必须拒绝轻量收据
        uid_obs = self.task("--branch", "demo", title="轻收据禁止冻结进观察部署")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid_obs, "--unit-only")
        self.invoke("task", "advance", uid_obs, "--rev", 2, "--stage", "observing", "--env", "prod",
                    "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-1", code=4)
        # 补跑完整门禁后恢复门禁通过
        full = self.call("gate", "run", "backend", tree, "--task", uid)
        self.assertEqual(full["passed"], {"unit": 5, "it": 2})
        chk_full = self.call("task", "check", uid, code=4)
        self.assertNotIn("backend:stale_gate", chk_full["gaps"])
        # 已有有效全量门禁的 standard 任务误传 --unit-only（含 --dry-run）须前置拦截，且不得污染 gate_rechecks 或破坏既有全量凭据
        self.invoke("gate", "run", "backend", tree, "--task", uid, "--unit-only", "--dry-run", code=4, error="INCOMPLETE")
        self.invoke("gate", "run", "backend", tree, "--task", uid, "--unit-only", code=4, error="INCOMPLETE")
        after_err = self.call("task", "show", uid)
        self.assertFalse(after_err.get("gate_rechecks"))
        chk_after = self.call("task", "check", uid, code=4)
        self.assertNotIn("backend:failed_gate", chk_after["gaps"])
        self.assertNotIn("backend:stale_gate", chk_after["gaps"])
        # 未配置 lightTestPhases 的仓库即使在 light 任务上误传 --unit-only（含 --dry-run）也须前置 fail-fast 且不污染已有全量门禁
        for r in repos_cfg["repos"]:
            if r["alias"] == "backend":
                r.pop("lightTestPhases", None)
        repos_path.write_text(json.dumps(repos_cfg, ensure_ascii=False), encoding="utf-8")
        uid_nolight = self.task("--branch", "demo", title="无 lightTestPhases 仓库误传 unit-only")["id"]
        self.call("gate", "run", "backend", tree, "--task", uid_nolight)
        self.invoke("gate", "run", "backend", tree, "--task", uid_nolight, "--unit-only", "--dry-run", code=4, error="INCOMPLETE")
        self.invoke("gate", "run", "backend", tree, "--task", uid_nolight, "--unit-only", code=4, error="INCOMPLETE")
        chk_nolight = self.call("task", "check", uid_nolight)
        self.assertTrue(chk_nolight["ready"])

    def test_context_payload_compact_skills_and_size_budget(self):
        # 构造与真实主力 Work 同等规模的完整口径：全局 .agents/skills + packs/coding/skills + 三层完整规则 + 1 活跃任务 + 1 确认方案
        shutil.copytree(ROOT / ".agents/skills", self.root / ".agents/skills", dirs_exist_ok=True)
        (self.root / "work/_personal").mkdir(parents=True, exist_ok=True)
        (self.root / "work/_personal/rules.md").write_text(
            "# 个人偏好\n- **单任务单目标**：不把无关改造打包进同一 Task/PR，拆分独立小单逐个收口。\n"
            "- **先算 ROI 再开工**：先明收益与成本，高价值优先，低收益洁癖不做。\n"
            "- **调优止损节奏**：先 profile 找 Top 瓶颈集中改，最多 2–3 轮验证即封版。\n"
            "- **先人话结论再展开**：直给核心结论、根因、选项与实测数字，不堆官话。\n",
            encoding="utf-8",
        )
        (self.home / "config/rules.md").write_text(
            "# 项目规则\n- **双仓**：主仓(Private)禁转 Public；公开仓(reference)仅按 Tag 单向导出并经 export_public --check 校验，禁自动推送，逐项授权。\n"
            "- **脱敏**：白名单禁私有名/本机路径/凭据；.local/ 不入库；优先减法。门禁 gate run；外部 Skill 授权后同步。\n",
            encoding="utf-8",
        )
        plan = self.call("plan", "create", "--repo", "backend", "--title", "低摩擦减负与快车道方案", data={"body": "方案正文"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        self.task("--branch", "demo", "--link", plan, title="活跃示例任务（真实口径体积守卫）")
        ctx_raw = self.invoke("context")
        payload_bytes = len(json.dumps(ctx_raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(payload_bytes, 5120, f"真实口径默认 context 体积超 5KB 预算：{payload_bytes} bytes")
        skills = ctx_raw["result"]["skills"]
        self.assertGreaterEqual(len(skills), 14)
        for s in skills:
            desc = s["description"]
            self.assertLessEqual(len(desc.encode("utf-8")), 42, f"skill {s['name']} 描述过长：{desc}")
            self.assertFalse(desc.endswith(("的", "与", "及", "或", "在", "为", "和", "并", "、")), f"skill {s['name']} 描述截断在虚词：{desc}")


if __name__ == "__main__":
    unittest.main()
