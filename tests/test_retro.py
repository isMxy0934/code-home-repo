"""只用临时会话和临时日志验证 Stop 与复盘命令。"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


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

    def call(self, *args, data="", ok=True):
        result = subprocess.run([self.cli, *args], input=data, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout.strip()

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
        self.assertEqual(json.loads(self.call(data="bad")), {"decision": "allow"})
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
                            cmd="task complete", ok=True, level="light", task_type="delivery", rev=4)),
            json.dumps(dict(at=(now_utc - timedelta(hours=1)).isoformat(), work="other",
                            cmd="task complete", ok=True, level="standard", task_type="delivery", rev=8)),
        ]
        events.write_text("\n".join(rows) + "\n", encoding="utf-8")

        m = json.loads(self.call("stats", "--days", "14", "--work", "demo"))
        self.assertEqual(m["total_events"], 4)
        self.assertEqual(m["failures"], 2)
        self.assertEqual(m["top_gaps"][0], {"gap": "stale_gate", "count": 1})
        self.assertEqual(m["gate_runs"]["total"], 2)
        self.assertEqual(m["gate_runs"]["passed"], 1)
        self.assertEqual(m["gate_runs"]["pass_rate"], 0.5)
        self.assertEqual(m["gate_runs"]["avg_duration_s"], 15.0)
        self.assertEqual(m["completed_tasks"], {
            "total": 1,
            "avg_rev": 4.0,
            "by_level": {"light": {"count": 1, "avg_rev": 4.0}},
            "by_pack": {"unknown": {"count": 1, "avg_rev": 4.0}},
            "by_type": {"delivery": {"count": 1, "avg_rev": 4.0}},
        })

        all_stats = json.loads(self.call("stats", "--days", "30"))
        self.assertEqual(all_stats["total_events"], 6)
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
