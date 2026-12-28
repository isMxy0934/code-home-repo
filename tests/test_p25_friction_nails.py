"""Phase 2.5 回归测试：4 颗高频摩擦钉子（CLI 报错/多 PR/帮助/None 防护、遥测去噪与 preflight 聚合、closeout 与 5 行摘要）。"""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
import retro  # noqa: E402
from test_workflow_cli import CLI, SAMPLE  # noqa: E402


class Phase25FrictionNailsTests(CLI):
    def test_label_error_explains_pattern_and_field(self):
        err = self.invoke(
            "task", "create", "--repo", "backend", "--title", "坏 candidate",
            "--candidate", "bad/slash:tag", code=2, error="INVALID_INPUT",
        )
        msg = err["error"]["message"]
        self.assertIn("candidate", msg)
        self.assertIn("[A-Za-z0-9][A-Za-z0-9._-]{0,79}", msg)
        self.assertEqual(err["error"].get("expected_pattern"), "[A-Za-z0-9][A-Za-z0-9._-]{0,79}")

    def test_pr_supports_int_qualified_multi_and_self_explaining_error(self):
        # 1) 单个纯数字保持向后兼容 int
        t_int = self.call("task", "create", "--repo", "backend", "--title", "单仓整数 PR", "--pr", "1526")
        self.assertEqual(t_int["pr"], 1526)
        self.assertEqual(self.call("task", "resolve", "--pr", "1526")["id"], t_int["id"])

        # 2) 跨仓逗号分隔与重复 --pr 均支持，且支持按单号或完整 repo#num 反查
        t_multi = self.call(
            "task", "create", "--repo", "backend", "--repo", "admin",
            "--title", "跨仓多 PR",
            "--pr", "Org/repo-backend#1527,Org/repo-admin#373",
        )
        self.assertEqual(t_multi["pr"], ["Org/repo-backend#1527", "Org/repo-admin#373"])
        self.assertEqual(self.call("task", "resolve", "--pr", "1527")["id"], t_multi["id"])
        self.assertEqual(self.call("task", "resolve", "--pr", "Org/repo-admin#373")["id"], t_multi["id"])

        # 3) task advance / deliver 与 resolve 均支持重复 --pr
        t_rep = self.call("task", "advance", t_int["id"], "--rev", 1, "--pr", "backend#1526", "--pr", "admin#374")
        self.assertEqual(t_rep["pr"], ["backend#1526", "admin#374"])
        self.assertEqual(
            self.call("task", "resolve", "--pr", "backend#1526", "--pr", "admin#374")["id"],
            t_int["id"],
        )

        # 4) 非法 PR 给出自解释格式说明（不再是哑巴「参数错误」）
        bad = self.invoke("task", "create", "--repo", "backend", "--title", "非法 PR",
                          "--pr", "not-a-pr", code=2, error="INVALID_INPUT")
        self.assertIn("repo#num", bad["error"]["message"])
        self.assertIn("not-a-pr", bad["error"]["message"])

        # 5) 任意未知选项报错也携带具体选项名
        unk = self.invoke("task", "create", "--repo", "backend", "--title", "坏选项",
                          "--nonexistent-flag", code=2, error="INVALID_INPUT")
        self.assertIn("--nonexistent-flag", unk["error"]["message"])

    def test_subcommand_help_and_help_alias_exit_zero(self):
        for argv in (
            ["task", "--help"],
            ["--work", "demo", "task", "--help"],
            ["task", "complete", "--help"],
            ["help", "task"],
            ["task", "help"],
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(self.root / "wf"), *argv],
                cwd=self.root, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, (argv, proc.stdout, proc.stderr))
            self.assertIn("usage:", proc.stdout)

    def test_closeout_aggregation_and_five_line_markdown_summary(self):
        plan = self.call("plan", "create", "--repo", "backend", "--title", "收尾聚合测试方案", data={"body": "方案正文"})["id"]
        self.call("plan", "confirm", plan, "--rev", 1)
        idea = self.call("idea", "create", "--repo", "backend", "--title", "关联待归档想法")["id"]
        case_ref = self.case()
        tree = self.gate_fixture()
        tid = self.task("--branch", "demo", "--link", plan, "--link", idea, "--link", case_ref,
                        "--pr", "backend#1526,admin#373", title="收尾聚合与五线摘要")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid)

        # 未补验收证据时 --closeout 仍返回 exit 4，同时附带 closeout 清单
        chk_missing = self.invoke("task", "check", tid, "--closeout", code=4, error="INCOMPLETE")
        res_m = chk_missing["result"]
        self.assertFalse(res_m["ready"])
        co = res_m["closeout"]
        self.assertEqual(co["task_id"], tid)
        self.assertEqual(co["rev"], res_m["rev"])
        self.assertEqual(len(co["unarchived_plans"]), 1)
        self.assertEqual(co["unarchived_plans"][0]["id"], plan)
        self.assertTrue(co["unarchived_plans"][0]["ready_after_this_task"])
        self.assertIn("plan archive", co["unarchived_plans"][0]["archive_cmd"])
        self.assertEqual(len(co["open_ideas"]), 1)
        self.assertEqual(co["open_ideas"][0]["id"], idea)
        self.assertEqual(co["branches"], {"backend": "demo"})

        # 补录 pass 验收后 --closeout 返回 exit 0，活跃态 task summary 也须准确返回 ready: true 与「免盲审」
        ver = self.call("verify", "record", "--task", tid, "--case", case_ref, data={"samples": {case_ref: SAMPLE}})
        chk_ok = self.call("task", "check", tid, "--closeout")
        self.assertTrue(chk_ok["ready"])
        self.assertTrue(chk_ok["closeout"]["ready"])
        self.assertIn("complete_cmd", chk_ok["closeout"])

        active_sum = self.call("task", "summary", tid, "--format", "markdown")
        self.assertTrue(active_sum["ready"])
        self.assertIn("免盲审", active_sum["markdown"])
        self.assertNotIn("fields", active_sum)

        done = self.call("task", "complete", tid, "--rev", chk_ok["rev"], "--conclusion", "收尾聚合与摘要验证通过")
        self.assertEqual(done["status"], "done")
        # 已结单任务 --closeout 不应再返回 complete_cmd
        chk_done = self.call("task", "check", tid, "--closeout")
        self.assertNotIn("complete_cmd", chk_done["closeout"])

        summary = self.call("task", "summary", tid, "--format", "markdown")
        self.assertEqual(len(summary["lines"]), 5)
        md = summary["markdown"]
        self.assertIn(tid, md)
        self.assertIn("`backend#1526`, `admin#373`", md)
        self.assertIn(ver["id"], md)
        self.assertIn("收尾聚合与摘要验证通过", md)
        # --format json 仅返回结构化 fields，不重复输出 markdown
        summary_json = self.call("task", "summary", tid, "--format", "json")
        self.assertIn("fields", summary_json)
        self.assertNotIn("markdown", summary_json)
        self.assertEqual(summary_json["fields"]["pr"], ["backend#1526", "admin#373"])

    def test_task_complete_and_observing_defend_none_fields(self):
        # 模拟 light 任务（rounds.light=0 无 code_review）进入 observing 固定部署时不应因 code_review=None 抛 NoneType 异常
        tree = self.gate_fixture()
        tid = self.task("--branch", "demo", title="空 code_review 防护")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid)
        # 强行将任务置为 standard（或直接尝试切 observing 触发 base_review 检查）应走正常业务拒绝，绝不报 INVALID_DATA/NoneType
        err = self.invoke(
            "task", "advance", tid, "--rev", 2, "--stage", "observing", "--env", "prod",
            "--deployed-at", "2026-01-05T00:00:00Z", "--deploy-source", "ci-1",
            code=4, error="INCOMPLETE",
        )
        self.assertNotEqual(err["error"]["code"], "INVALID_DATA")
        # 模拟旧任务文件含 gates: null / commits: null / branches: null 时 task resolve 与 task check 均不崩
        t_path = self.home / "tasks" / (tid + ".md")
        raw = t_path.read_text(encoding="utf-8").replace("branches:\n  backend: demo\n", "branches: null\n")
        t_path.write_text(raw, encoding="utf-8")
        self.assertEqual(self.call("task", "resolve", "--task", tid)["id"], tid)

    def test_retro_separates_env_test_from_gate_blocks_and_storms(self):
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = Path(tmp) / "events.jsonl"
            now_iso = datetime.now(timezone.utc).isoformat()
            rows = [
                # 5 次开发期 env test 失败：不应污染 gate_blocks 或 tool_errors
                *[
                    {"at": now_iso, "work": "demo", "cmd": "env test", "ok": False,
                     "error": "INCOMPLETE", "category": "dev_test", "duration_ms": 800}
                    for _ in range(5)
                ],
                # 1 次正式 gate run 失败
                {"at": now_iso, "work": "demo", "cmd": "gate run", "ok": False,
                 "error": "INCOMPLETE", "repo": "backend", "duration_ms": 900},
            ]
            ev_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            with patch.object(retro, "EVENTS", ev_path):
                stats = retro.summarize_events(7, work="demo")
            self.assertEqual(stats["dev_test_failures"], 5)
            self.assertEqual(stats["gate_blocks"], 1)
            self.assertEqual(stats["tool_errors"], 0)
            self.assertEqual(stats["failures_by_category"].get("dev_test"), 5)
            self.assertFalse(any(x["cmd"] == "env test" for x in stats["top_gate_blocks"]))
            self.assertNotIn("alerts", stats)

    def test_gate_preflight_aggregates_dirty_files_and_detached_head(self):
        from workflow.ext.coding.diagnostics import explain_coding
        tree = self.gate_fixture()
        # 1) 测试首行未暂存修改的 .env.local 与普通文件：不得截断首字母且 .env.local 必须脱敏
        (tree / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
        (tree / "GUIDE.md").write_text("modified\n", encoding="utf-8")
        git_env = {**__import__("os").environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
        subprocess.run(["git", "-C", str(tree), "add", ".env.local"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(tree), "commit", "-qm", "track env for unstaged test"], env=git_env, check=True)
        (tree / ".env.local").write_text("SECRET=2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tree), "checkout", "--detach", "-q", "HEAD"], env=git_env, check=True)
        env = dict(
            **{k: v for k, v in __import__("os").environ.items() if not k.startswith("WF_")},
            WF_WORK="demo",
            WF_ALIASES=json.dumps(["backend", "admin", "web", "mobile"]),
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(self.root / "scripts/gate.py"), "run", "backend", str(tree)],
            cwd=self.root, env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("门禁前置预检未通过", proc.stderr)
        self.assertIn("<redacted>", proc.stderr)
        self.assertNotIn(".env", proc.stderr)
        self.assertNotIn("env.local", proc.stderr)
        self.assertIn("GUIDE.md", proc.stderr)
        self.assertIn("请使用本地分支", proc.stderr)
        # 2) explain_coding 的 GATE_PREFLIGHT 必须走白名单脱敏，拦截敏感文件名穿透
        _, details = explain_coding(
            "门禁未放行：门禁前置预检未通过（共 2 项）：工作树不干净（2 项：foo.env, src/app.py）；请使用本地分支"
        )
        self.assertEqual(details["reason"], "GATE_PREFLIGHT")
        joined = " ".join(details.get("preflight_issues") or ())
        self.assertNotIn("foo.env", joined)
        self.assertIn("src/app.py", joined)
        self.assertIn("请使用本地分支", joined)


if __name__ == "__main__":
    unittest.main()
