"""只用临时会话和临时日志验证 Stop 与复盘命令。"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import retro as retro_mod  # noqa: E402

_RETRO_LOCK = threading.Lock()


class Retro(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cli = self.home / "scripts/retro.py"
        self.cli.parent.mkdir()
        shutil.copy(SCRIPTS / "retro.py", self.cli.parent)
        self.index = self.home / ".local/retro/pending.json"
        self.log = self.home / "example.jsonl"
        self.log.write_text('{"type":"GENERIC"}\n')

    def call(self, *args, data="", ok=True, force_subprocess=False):
        use_sub = force_subprocess or os.environ.get("WF_TEST_SUBPROCESS") == "1"
        acquired = False
        if not use_sub:
            acquired = _RETRO_LOCK.acquire(blocking=False)
            if not acquired:
                use_sub = True
        if use_sub:
            result = subprocess.run([self.cli, *args], input=data, text=True, capture_output=True)
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            return result.stdout.strip()
        try:
            old_q, old_e, old_r = retro_mod.QUEUE, retro_mod.EVENTS, retro_mod.RUNS
            old_argv = sys.argv
            old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
            out_buf, err_buf = io.StringIO(), io.StringIO()
            retro_mod.QUEUE = self.home / ".local/retro/pending.json"
            retro_mod.EVENTS = self.home / ".local/retro/events.jsonl"
            retro_mod.RUNS = self.home / ".local/retro/runs.jsonl"
            sys.argv = [str(self.cli), *map(str, args)]
            sys.stdin, sys.stdout, sys.stderr = io.StringIO(data), out_buf, err_buf
            rc = 0
            try:
                if not args:
                    try:
                        retro_mod.main()
                    except Exception:
                        print("未能登记会话，请检查 Stop 输入和本地复盘索引。", file=sys.stderr)
                    print('{"decision":"allow"}')
                else:
                    retro_mod.main()
            except SystemExit as exc:
                if isinstance(exc.code, int):
                    rc = exc.code
                elif exc.code is not None:
                    print(exc.code, file=sys.stderr)
                    rc = 1
            except Exception as exc:
                print(exc, file=sys.stderr)
                rc = 1
            finally:
                retro_mod.QUEUE, retro_mod.EVENTS, retro_mod.RUNS = old_q, old_e, old_r
                sys.argv = old_argv
                sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
            self.assertEqual(rc == 0, ok, err_buf.getvalue())
            return out_buf.getvalue().strip()
        finally:
            if acquired:
                _RETRO_LOCK.release()

    def stop(self, cid, transcript_path=None, **extra):
        payload = dict(conversationId=cid, transcriptPath=str(transcript_path or self.log), **extra)
        self.assertEqual(json.loads(self.call(data=json.dumps(payload))), {"decision": "allow"})

    def pending(self, *args):
        return {r["conversation_id"]: r for r in map(json.loads, self.call("pending", *args).splitlines())}

    def test_fresh_queue_and_no_input_text(self):
        self.assertFalse(self.pending("--all"))
        self.assertFalse(self.index.exists())
        self.stop("a", lastUserInput="sample-input-9921")
        self.assertEqual(set(self.pending()), {"a"})
        self.assertNotIn("sample-input-9921", self.index.read_text())
        self.assertNotIn("sample-input-9921", self.call("pending"))

    def test_incomplete_metadata_and_subagents(self):
        self.stop("uncertain")
        self.stop("child", parentConversationId="parent", lastUserInput="task")
        self.assertFalse(self.pending())
        self.assertEqual(set(self.pending("--all")), {"uncertain"})
        before = self.index.read_bytes()
        self.log.write_text('bad line\n{"type":"GENERIC","content":"USER_INPUT"}\n')
        self.assertFalse(self.pending())
        self.log.write_text('bad line\n{"type":"USER_INPUT"}\n')
        self.assertEqual(set(self.pending()), {"uncertain"})
        self.log.unlink()
        self.assertFalse(self.pending())
        self.assertEqual(self.index.read_bytes(), before)

    def test_review_race_and_partial_batch(self):
        for cid in ("a", "b"):
            self.stop(cid, lastUserInput="task")
        snapshot = [r["review_token"] for r in self.pending().values()]
        self.stop("a")
        self.call("reviewed", *snapshot, ok=False)
        self.assertEqual(set(self.pending()), {"a"})
        self.call("reviewed", "a", ok=False)
        self.call("reviewed", self.pending()["a"]["review_token"])
        self.assertFalse(self.pending("--all"))
        self.stop("a", lastUserInput="more")
        self.assertEqual(self.pending()["a"]["turns"], 1)

    def test_ten_distinct_sessions_and_no_duplicate_reminders(self):
        self.stop("unknown")
        for i in range(9):
            self.stop(str(i), lastUserInput="task")
        self.stop("0")
        self.assertFalse(self.call("remind"))
        self.stop("9", lastUserInput="task")
        snapshot = self.pending()
        with ThreadPoolExecutor(2) as pool:
            messages = list(pool.map(lambda _: self.call("remind"), range(2)))
        self.assertEqual(sum(bool(m) for m in messages), 1)
        self.assertEqual(set(snapshot), set(self.pending()))
        self.stop("9")
        self.assertFalse(self.call("remind"))
        self.call("reviewed", snapshot["0"]["review_token"])
        self.stop("0", lastUserInput="more")
        for i in range(10, 19):
            self.stop(str(i), lastUserInput="task")
        self.assertIn("19", self.call("remind"))
        self.assertFalse(self.call("remind"))

    def test_remind_includes_open_feedback_count_when_sessions_reach_threshold(self):
        fb_dir = self.home / "work/demo/feedback"
        fb_dir.mkdir(parents=True)
        (fb_dir / "FB-111111111111.md").write_text('---\n{"id":"FB-111111111111","status":"open"}\n---\n', encoding="utf-8")
        (fb_dir / "FB-222222222222.md").write_text('---\n{"id":"FB-222222222222","status":"archived"}\n---\n', encoding="utf-8")
        for i in range(10):
            self.stop(f"s-{i}", lastUserInput="task")
        old_work = os.environ.get("WF_WORK")
        os.environ["WF_WORK"] = "demo"
        try:
            msg = self.call("remind")
        finally:
            if old_work is None:
                os.environ.pop("WF_WORK", None)
            else:
                os.environ["WF_WORK"] = old_work
        self.assertIn("10 个会话待复盘", msg)
        self.assertIn("1 条未处理反馈", msg)

    def test_concurrent_stop(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.stop, ["a"] * 8))
        self.assertEqual(self.pending("--all")["a"]["turns"], 8)

    def test_read_only_checks_and_small_backlog_do_not_write(self):
        self.stop("a", lastUserInput="test")
        before = self.index.read_bytes()
        self.pending()
        self.assertFalse(self.call("remind"))
        self.assertEqual(before, self.index.read_bytes())

    def test_hook_fails_open_without_destroying_index(self):
        self.assertEqual(json.loads(self.call(data="bad", force_subprocess=True)), {"decision": "allow"})
        self.assertFalse(self.index.exists())
        self.stop("a")
        self.index.write_text("broken\n" + self.index.read_text())
        before = self.index.read_bytes()
        self.stop("b")
        self.call("pending", ok=False)
        self.assertEqual(before, self.index.read_bytes())

    def test_stats_empty_and_aggregates_events_with_filters(self):
        from datetime import datetime, timedelta, timezone
        empty = json.loads(self.call("stats", "--days", "14"))
        self.assertEqual(empty["total_events"], 0)
        self.assertIsNone(empty["gate_runs"]["pass_rate"])
        self.assertFalse((self.home / ".local").exists())
        self.call("stats", "--days", "0", ok=False)

        events = self.home / ".local/retro/events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        now_utc = datetime.now(timezone.utc)
        rows = [
            "corrupted-json-line",
            json.dumps(dict(at=(now_utc - timedelta(days=20)).isoformat(), work="demo",
                            cmd="task complete", ok=False, error="INCOMPLETE", gaps=["stale_gate"])),
            json.dumps(dict(at=(now_utc - timedelta(days=2)).isoformat(), work="demo",
                            cmd="task complete", ok=False, error="INCOMPLETE", gaps=["stale_gate", "missing_code_review"])),
            json.dumps(dict(at=(now_utc - timedelta(days=1)).isoformat(), work="demo",
                            cmd="gate run", ok=False, error="INCOMPLETE", repo="backend", duration_ms=12000)),
            json.dumps(dict(at=(now_utc - timedelta(hours=5)).isoformat(), work="demo",
                            cmd="gate run", ok=True, repo="backend", duration_ms=18000)),
            json.dumps(dict(at=(now_utc - timedelta(hours=2)).isoformat(), work="demo",
                            cmd="task advance", ok=True, verdict="blocked", level="standard", rework_rounds=1)),
            json.dumps(dict(at=(now_utc - timedelta(hours=2)).isoformat(), work="demo",
                            cmd="task advance", ok=True, verdict="blocked", level="standard",
                            rework_rounds=2, rework_limit_reached=True)),
            json.dumps(dict(at=(now_utc - timedelta(hours=1)).isoformat(), work="demo",
                            cmd="task advance", ok=True, verdict="pass", resolved=True, level="standard", rework_rounds=1)),
            json.dumps(dict(at=(now_utc - timedelta(hours=2)).isoformat(), work="demo",
                            cmd="task complete", ok=True, level="light", task_type="delivery", rev=4)),
            json.dumps(dict(at=(now_utc - timedelta(hours=1)).isoformat(), work="other",
                            cmd="task complete", ok=True, level="standard", task_type="delivery", rev=8)),
        ]
        events.write_text("\n".join(rows) + "\n", encoding="utf-8")

        m = json.loads(self.call("stats", "--days", "14", "--work", "demo"))
        self.assertEqual(m["total_events"], 7)
        self.assertEqual(m["failures"], 2)
        self.assertEqual(m["tool_errors"], 0)
        self.assertEqual(m["gate_blocks"], 2)
        self.assertEqual(m["top_gaps"][0], {"gap": "stale_gate", "count": 1})
        self.assertEqual(m["gate_runs"]["total"], 2)
        self.assertEqual(m["gate_runs"]["passed"], 1)
        self.assertEqual(m["gate_runs"]["pass_rate"], 0.5)
        self.assertEqual(m["gate_runs"]["avg_duration_s"], 15.0)
        self.assertEqual(m["code_reviews"], {
            "total": 3,
            "passed": 1,
            "blocked": 2,
            "resolved": 1,
            "block_rate": 0.6667,
            "limit_reached": 1,
        })
        self.assertEqual(m["completed_tasks"], {
            "total": 1,
            "avg_rev": 4.0,
            "by_level": {"light": {"count": 1, "avg_rev": 4.0}},
            "by_pack": {"unknown": {"count": 1, "avg_rev": 4.0}},
            "by_type": {"delivery": {"count": 1, "avg_rev": 4.0}},
        })

        all_stats = json.loads(self.call("stats", "--days", "30"))
        self.assertEqual(all_stats["total_events"], 9)
        self.assertEqual(all_stats["completed_tasks"]["total"], 2)
        self.assertEqual(all_stats["completed_tasks"]["avg_rev"], 6.0)

    def test_reviewed_prunes_only_confirmed_no_input_entries(self):
        zombie_log = self.home / "zombie.jsonl"
        zombie_log.write_text('bad line\n{"type":"GENERIC","content":"USER_INPUT"}\n')
        input_log = self.home / "input.jsonl"
        input_log.write_text('{"type":"GENERIC"}\n{"type":"USER_INPUT"}\n')
        missing_log = self.home / "missing.jsonl"
        symlink_log = self.home / "link.jsonl"
        symlink_log.symlink_to(zombie_log)
        empty_log = self.home / "empty.jsonl"
        empty_log.write_text("")
        non_jsonl = self.home / "notes.txt"
        non_jsonl.write_text('{"type":"GENERIC"}\n')

        self.stop("reviewed-ok", lastUserInput="task")
        self.stop("zombie", transcript_path=zombie_log)
        self.stop("with-input", transcript_path=input_log)
        self.stop("missing", transcript_path=missing_log)
        self.stop("symlinked", transcript_path=symlink_log)
        self.stop("empty", transcript_path=empty_log)
        self.stop("non-jsonl", transcript_path=non_jsonl)
        self.stop("relative", transcript_path="zombie.jsonl")

        preserved = {"with-input", "missing", "symlinked", "empty", "non-jsonl", "relative"}
        if os.geteuid() != 0:
            unreadable_log = self.home / "unreadable.jsonl"
            unreadable_log.write_text('{"type":"GENERIC"}\n')
            self.addCleanup(unreadable_log.chmod, 0o600)
            unreadable_log.chmod(0o000)
            self.stop("unreadable", transcript_path=unreadable_log)
            preserved.add("unreadable")

        before = self.index.read_bytes()
        self.call("reviewed", "0" * 32, ok=False)
        self.assertEqual(self.index.read_bytes(), before)

        token = self.pending()["reviewed-ok"]["review_token"]
        out = self.call("reviewed", token)
        self.assertIn("已复盘 1 个会话", out)
        self.assertIn("已清理 1 条", out)
        self.assertEqual(set(self.pending("--all")), preserved)
        self.assertEqual(set(self.pending()), {"with-input"})

        out2 = self.call("reviewed", self.pending()["with-input"]["review_token"])
        self.assertEqual(out2, "已复盘 1 个会话。")
        self.assertEqual(set(self.pending("--all")), preserved - {"with-input"})

    def test_configured_worker_markers_filtered_from_pending_remind_and_pruned(self):
        markers_file = self.home / ".local/retro/ignore-markers.txt"
        markers_file.parent.mkdir(parents=True, exist_ok=True)
        markers_file.write_text(
            "# 本地自动化与派发子会话前缀过滤配置\n\n"
            "[DISPATCHED_WORKER_SESSION]\n"
            "   # 行首带空白的注释也应忽略\n"
            "[AUTOMATED_RUN_SESSION]\n\n",
            encoding="utf-8",
        )

        worker_log = self.home / "worker.jsonl"
        worker_log.write_text(json.dumps({
            "type": "USER_INPUT",
            "content": "<USER_REQUEST> [DISPATCHED_WORKER_SESSION] run assigned task ...",
        }) + "\n")
        auto_log = self.home / "auto.jsonl"
        auto_log.write_text(json.dumps({
            "type": "USER_INPUT",
            "content": "<USER_REQUEST> [AUTOMATED_RUN_SESSION] scheduled run.",
        }) + "\n")
        human_log = self.home / "human.jsonl"
        human_log.write_text(json.dumps({"type": "USER_INPUT", "content": "帮我复盘今天的工作流"}) + "\n")

        # 1. 命中本机 ignore-markers.txt 的 Worker 与自动化会话直接跳过入队（含后续无 marker 的多轮对话），不污染 pending.json
        for i in range(10):
            self.stop(
                f"w-{i}",
                transcript_path=worker_log,
                lastUserInput="[DISPATCHED_WORKER_SESSION] run assigned task",
            )
        self.stop("auto-1", transcript_path=auto_log, lastUserInput="[AUTOMATED_RUN_SESSION] scheduled run.")
        worker_log.write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST> [DISPATCHED_WORKER_SESSION] run assigned task"}) + "\n"
            + json.dumps({"type": "USER_INPUT", "content": "coordinator follow-up reply"}) + "\n"
        )
        self.stop("w-0", transcript_path=worker_log, lastUserInput="coordinator follow-up reply")
        self.assertFalse(self.pending("--all"))
        self.assertFalse(self.call("remind"))

        # 2. 兼容历史 pending.json（has_input=True 且无 kind，以及旧 kind=worker），读取 jsonl 后识别为 worker 并过滤
        self.index.parent.mkdir(parents=True, exist_ok=True)
        rows = {
            "legacy-worker": {
                "turns": 1, "reminded": False, "has_input": True,
                "transcript_path": str(worker_log), "review_token": "a" * 32,
            },
            "old-worker": {
                "turns": 1, "reminded": False, "has_input": False, "kind": "worker",
                "transcript_path": str(worker_log), "review_token": "b" * 32,
            },
        }
        self.index.write_text(json.dumps(rows), encoding="utf-8")
        self.assertNotIn("legacy-worker", self.pending())
        self.assertEqual(self.pending("--all")["legacy-worker"]["kind"], "worker")
        self.assertEqual(self.pending("--all")["old-worker"]["kind"], "worker")

        # 3. 真实人类会话进默认 pending，且 reviewed 时自动清理遗留 worker 噪音
        self.stop("human-1", transcript_path=human_log, lastUserInput="帮我复盘今天的工作流")
        self.assertEqual(set(self.pending()), {"human-1"})
        self.assertEqual(self.pending()["human-1"]["kind"], "main")
        out = self.call("reviewed", self.pending()["human-1"]["review_token"])
        self.assertIn("已复盘 1 个会话", out)
        self.assertIn("已清理 2 条", out)
        self.assertFalse(self.pending("--all"))

    def test_ignore_markers_missing_comments_and_symlink_rejection(self):
        # 1. 配置文件缺失时安全返回空元组，仅依赖通用 isSubagent/parentConversationId 过滤
        worker_text = "[DISPATCHED_WORKER_SESSION] payload"
        self.stop("normal-without-config", lastUserInput=worker_text)
        self.stop("sub-flag", isSubagent=True, lastUserInput="sub task")
        self.stop("sub-parent", parentConversationId="p-1", lastUserInput="child task")
        self.assertEqual(set(self.pending()), {"normal-without-config"})

        # 2. 配置文件仅含空行与注释行时不会误过滤
        markers_file = self.home / ".local/retro/ignore-markers.txt"
        markers_file.parent.mkdir(parents=True, exist_ok=True)
        markers_file.write_text("\n# comment only\n   \n# [DISPATCHED_WORKER_SESSION]\n", encoding="utf-8")
        self.stop("still-normal", lastUserInput=worker_text)
        self.assertIn("still-normal", self.pending())

        # 3. ignore-markers.txt 为软链接时必须拒绝加载（fail-safe 返回空元组，不沿软链读取）
        external_markers = self.home / "outside-markers.txt"
        external_markers.write_text("[DISPATCHED_WORKER_SESSION]\n", encoding="utf-8")
        markers_file.unlink()
        markers_file.symlink_to(external_markers)
        self.stop("symlink-ignored", lastUserInput=worker_text)
        self.assertIn("symlink-ignored", self.pending())

        # 4. .local/retro 目录本身为软链接时同样拒绝加载
        old_q = retro_mod.QUEUE
        try:
            real_dir = self.home / "real-retro"
            real_dir.mkdir()
            (real_dir / "ignore-markers.txt").write_text("[DISPATCHED_WORKER_SESSION]\n", encoding="utf-8")
            sym_local = self.home / "sym-local"
            sym_local.mkdir()
            sym_retro = sym_local / "retro"
            sym_retro.symlink_to(real_dir)
            retro_mod.QUEUE = sym_retro / "pending.json"
            self.assertEqual(retro_mod._load_ignore_markers(), ())
        finally:
            retro_mod.QUEUE = old_q

    def test_sandbox_permission_error_preserves_known_main_and_stats_splits_errors(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("retro_mod", self.cli)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from unittest.mock import patch

        known_main = {"has_input": True, "kind": "main", "transcript_path": str(self.log)}
        unlabeled = {"has_input": False, "transcript_path": str(self.log)}
        with patch.object(mod.os, "lstat", side_effect=PermissionError("sandbox blocked")):
            self.assertEqual(mod.input_state(known_main), "yes")
            self.assertEqual(mod.input_state(unlabeled), "unknown")

        from datetime import datetime, timezone
        events = self.home / ".local/retro/events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [
            json.dumps(dict(at=now_iso, work="demo", cmd="doctor", ok=False, error="INCOMPLETE")),
            json.dumps(dict(at=now_iso, work="demo", cmd="task resolve", ok=False, error="NOT_FOUND")),
            json.dumps(dict(at=now_iso, work="demo", cmd="verify record", ok=False, error="INCOMPLETE", status="unknown")),
            json.dumps(dict(at=now_iso, work="demo", cmd="task check", ok=False, error="INCOMPLETE", gaps=["missing_code_review"])),
            json.dumps(dict(at=now_iso, work="demo", cmd="context", ok=False, error="UNAVAILABLE")),
        ]
        events.write_text("\n".join(rows) + "\n", encoding="utf-8")
        st = json.loads(self.call("stats", "--days", "14", "--work", "demo"))
        self.assertEqual(st["total_events"], 2)
        self.assertEqual(st["gate_blocks"], 1)
        self.assertEqual(st["tool_errors"], 1)
        self.assertEqual(st["top_tool_errors"], [{"cmd": "context", "error": "UNAVAILABLE", "count": 1}])
        self.assertEqual(st["top_gate_blocks"], [{"cmd": "task check", "error": "INCOMPLETE", "count": 1}])
        self.assertEqual(st["autonomy_runs"], {"total": 0, "by_outcome": {}, "by_mode": {}, "top_reasons": []})

    def test_run_log_isolation_stats_aggregation_and_fail_closed_guards(self):
        from datetime import datetime, timedelta, timezone

        # 1. 正常写入 runs.jsonl，完全不创建或污染 events.jsonl
        r1 = json.loads(self.call(
            "run-log", "--work", "demo", "--mode", "closed-loop",
            "--outcome", "merged", "--reason", "none", "--task", "TASK-0123456789ab",
        ))
        self.assertEqual(r1["schema"], 1)
        self.assertEqual(r1["work"], "demo")
        self.assertEqual(r1["mode"], "closed-loop")
        self.assertEqual(r1["task"], "TASK-0123456789ab")
        self.assertEqual(r1["outcome"], "merged")
        self.assertEqual(r1["reason"], "none")
        self.assertIsInstance(r1["at"], str)

        r2 = json.loads(self.call(
            "run-log", "--work", "demo", "--mode", "closed-loop",
            "--outcome", "stopped", "--reason", "effect_not_met",
        ))
        self.assertIsNone(r2["task"])
        self.call(
            "run-log", "--work", "demo", "--mode", "supervised",
            "--outcome", "rejected", "--reason", "human_rejected", "--task", "TASK-abcdef012345",
        )
        self.call(
            "run-log", "--work", "other", "--mode", "closed-loop",
            "--outcome", "stopped", "--reason", "effect_not_met",
        )
        self.assertFalse((self.home / ".local/retro/events.jsonl").exists())

        # 追加一条过窗口历史记录与一条坏行，验证 --days 与 --work 过滤
        runs_file = self.home / ".local/retro/runs.jsonl"
        old_iso = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        with runs_file.open("a", encoding="utf-8") as stream:
            stream.write("not-json\n")
            stream.write(json.dumps(dict(
                schema=1, at=old_iso, work="demo", mode="closed-loop",
                task=None, outcome="stopped", reason="rework_limit",
            )) + "\n")

        st_demo = json.loads(self.call("stats", "--days", "14", "--work", "demo"))
        self.assertEqual(st_demo["total_events"], 0)
        self.assertEqual(st_demo["failures"], 0)
        self.assertEqual(st_demo["autonomy_runs"], {
            "total": 3,
            "by_outcome": {"merged": 1, "rejected": 1, "stopped": 1},
            "by_mode": {"closed-loop": 2, "supervised": 1},
            "top_reasons": [
                {"reason": "effect_not_met", "count": 1},
                {"reason": "human_rejected", "count": 1},
            ],
        })

        st_all = json.loads(self.call("stats", "--days", "30"))
        self.assertEqual(st_all["autonomy_runs"]["total"], 5)
        self.assertEqual(st_all["autonomy_runs"]["top_reasons"][0], {"reason": "effect_not_met", "count": 2})

        # 2. 非法枚举、非法任务号与缺失 mode（无 workflow 包时）均 fail-closed 拒绝
        self.call("run-log", "--work", "demo", "--mode", "closed-loop", "--outcome", "unknown", "--reason", "none", ok=False)
        self.call("run-log", "--work", "demo", "--mode", "closed-loop", "--outcome", "stopped", "--reason", "/tmp/leak", ok=False)
        self.call("run-log", "--work", "demo", "--mode", "auto", "--outcome", "stopped", "--reason", "gate_fail", ok=False)
        self.call("run-log", "--work", "demo", "--mode", "closed-loop", "--outcome", "stopped", "--reason", "gate_fail", "--task", "TASK-bad", ok=False)
        self.call("run-log", "--work", "demo", "--outcome", "stopped", "--reason", "gate_fail", ok=False)

        # 3. runs.jsonl 为软链接或硬链接时 fail-closed 拒绝且不写入目标文件
        victim = self.home / "victim.txt"
        victim.write_text("clean\n", encoding="utf-8")
        runs_file.unlink()
        runs_file.symlink_to(victim)
        self.call("run-log", "--work", "demo", "--mode", "closed-loop", "--outcome", "merged", "--reason", "none", ok=False)
        self.assertEqual(victim.read_text(encoding="utf-8"), "clean\n")

        runs_file.unlink()
        os.link(victim, runs_file)
        self.call("run-log", "--work", "demo", "--mode", "closed-loop", "--outcome", "merged", "--reason", "none", ok=False)
        self.assertEqual(victim.read_text(encoding="utf-8"), "clean\n")
