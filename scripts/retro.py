#!/usr/bin/env python3
"""Stop 登记待复盘会话。命令行查询、确认本轮审阅或领取收尾提醒。"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from pathlib import Path

QUEUE = Path(__file__).resolve().parents[1] / ".local/retro/pending.json"
EVENTS = QUEUE.parent / "events.jsonl"
RUNS = QUEUE.parent / "runs.jsonl"
_DEFAULT_QUEUE, _DEFAULT_EVENTS, _DEFAULT_RUNS = QUEUE, EVENTS, RUNS
REMIND_AFTER = 10
RUN_OUTCOMES = ("merged", "stopped", "rejected")
RUN_REASONS = (
    "none", "protected_path", "risk_escalation", "rework_limit", "gate_fail",
    "effect_not_met", "non_ff", "ambiguous_goal", "env_unavailable", "human_rejected",
)
RUN_MODES = ("supervised", "closed-loop")
_WORK_RE = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
_TASK_RE = re.compile(r"TASK-[a-f0-9]{12}")
def _ignore_markers_path():
    return QUEUE.parent / "ignore-markers.txt"


def _load_ignore_markers():
    path = _ignore_markers_path()
    local_dir, retro_dir = path.parent.parent, path.parent
    try:
        for p in (local_dir, retro_dir, path):
            if p.is_symlink():
                return ()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return ()
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
                fd = -1
                raw = stream.read(65536)
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError:
        return ()
    return tuple(
        s for line in raw.splitlines()
        if (s := line.strip()) and not s.startswith("#")
    )


def _is_worker_input(raw, markers=None):
    if not isinstance(raw, str) or not raw:
        return False
    active = _load_ignore_markers() if markers is None else markers
    return any(marker in raw for marker in active)


def load():
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save(rows):
    with tempfile.TemporaryDirectory(dir=QUEUE.parent) as temp:
        path = Path(temp) / "pending.json"
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        path.replace(QUEUE)


def _transcript_is_worker(raw_path):
    if not isinstance(raw_path, str) or not raw_path:
        return False
    path = Path(raw_path)
    try:
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.suffix != ".jsonl":
            return False
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "USER_INPUT":
                    return _is_worker_input(event.get("content") or "")
    except (OSError, ValueError):
        return False
    return False


def register(rows, event):
    cid, path = event["conversationId"], event["transcriptPath"]
    if not all(isinstance(x, str) and x.strip() for x in (cid, path)):
        return
    if event.get("isSubagent") or event.get("parentConversationId"):
        return
    last_input = (event.get("lastUserInput") or "").strip()
    existing = rows.get(cid)
    if existing is None:
        if _is_worker_input(last_input) or _transcript_is_worker(path):
            return
    elif existing.get("kind") == "worker":
        return
    row = rows.setdefault(cid, {"turns": 0, "reminded": False, "has_input": False})
    row.update(
        transcript_path=path,
        turns=row["turns"] + 1,
        review_token=secrets.token_hex(16),
        updated=datetime.now(timezone.utc).isoformat(),
    )
    if last_input:
        if _is_worker_input(last_input):
            if row.get("kind") != "main":
                rows.pop(cid, None)
                save(rows)
                return
        else:
            row["has_input"] = True
            row["kind"] = "main"
    save(rows)


def input_state(row):
    """判定会话是否有真实用户输入：'yes' 人类主会话，'worker' 派发/自动化子会话，'no' 已确认无输入，'unknown' 无法确认。"""
    if row.get("kind") == "worker":
        return "worker"
    raw = row.get("transcript_path")
    if not isinstance(raw, str) or not raw:
        return "unknown"
    path = Path(raw)
    if not path.is_absolute():
        return "unknown"
    is_known_main = bool(row.get("has_input") and row.get("kind") == "main")
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not st.st_size:
            return "unknown"
        if is_known_main:
            return "yes"
        # 未明确标记 kind 或未提供最后一句时，从 jsonl 的 USER_INPUT 核验是否属于派发/自动化 Worker。
        if path.suffix != ".jsonl":
            return "yes" if row.get("has_input") else "unknown"
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "USER_INPUT":
                    content = event.get("content") or ""
                    if _is_worker_input(content):
                        return "worker"
                    return "yes"
        return "yes" if row.get("has_input") else "no"
    except PermissionError:
        return "yes" if is_known_main else "unknown"
    except (OSError, ValueError):
        return "unknown"


def has_user_input(row):
    return input_state(row) == "yes"


def review(rows, tokens, prunable=()):
    selected = [cid for cid, row in rows.items() if row["review_token"] in tokens]
    for cid in selected:
        del rows[cid]
    pruned = []
    if selected:
        pruned = [cid for cid, row in rows.items() if row["review_token"] in prunable]
        for cid in pruned:
            del rows[cid]
        save(rows)
    if pruned:
        print(f"已复盘 {len(selected)} 个会话，已清理 {len(pruned)} 条无输入或派发 Worker 条目。")
    else:
        print(f"已复盘 {len(selected)} 个会话。")
    if len(selected) != len(tokens):
        sys.exit("部分版本已变化或已处理。请重新检查待审列表，读完新增内容后再确认。")


EXPECTED_GATE_BLOCK_CMDS = frozenset(("task check", "task complete", "gate run", "verify record"))


def _runs_path():
    if RUNS != _DEFAULT_RUNS:
        return RUNS
    if EVENTS != _DEFAULT_EVENTS:
        return EVENTS.parent / "runs.jsonl"
    if QUEUE != _DEFAULT_QUEUE:
        return QUEUE.parent / "runs.jsonl"
    return RUNS


def _resolve_work_mode(work_name):
    root = _runs_path().parents[2]
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from workflow import core as wf_core, packs as wf_packs
    except ImportError:
        raise ValueError("无法读取 Work 生效的 autonomy.mode，请显式传入 --mode 或通过 ./wf 调用。") from None
    cur = root
    for part in ("work", work_name, "config", "work.json"):
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"禁止软链接路径：{part}")
    work_json = cur
    work_ctx = {"name": work_name}
    if work_json.is_file():
        meta = json.loads(work_json.read_text(encoding="utf-8"))
        if isinstance(meta, dict):
            work_ctx = {**meta, "name": work_name}
    try:
        return wf_packs.resolve_workflow(work_ctx, root=root).autonomy.mode
    except wf_core.Error as exc:
        raise ValueError(str(exc)) from None


def _open_safe_append(path):
    if path.is_symlink():
        raise ValueError(f"禁止软链接路径：{path.name}")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError(f"禁止非普通文件或硬链接：{path.name}")
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def record_run(work, outcome, reason, *, mode=None, task=None):
    if not isinstance(work, str) or not _WORK_RE.fullmatch(work) or len(work) > 64:
        raise ValueError("work 名称无效。")
    if outcome not in RUN_OUTCOMES:
        raise ValueError(f"无效的 outcome：{outcome}")
    if reason not in RUN_REASONS:
        raise ValueError(f"无效的 reason：{reason}")
    effective_mode = _resolve_work_mode(work) if mode is None else mode
    if effective_mode not in RUN_MODES:
        raise ValueError(f"无效的 mode：{effective_mode}")
    if task is not None and (not isinstance(task, str) or not _TASK_RE.fullmatch(task)):
        raise ValueError("task 编号格式无效。")

    runs_path = _runs_path()
    retro_dir, local_dir, lock_path = runs_path.parent, runs_path.parent.parent, runs_path.with_suffix(".lock")
    for p in (local_dir, retro_dir, runs_path, lock_path):
        if p.is_symlink():
            raise ValueError(f"禁止软链接路径：{p.name}")
    retro_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if local_dir.is_symlink() or retro_dir.is_symlink():
        raise ValueError("禁止软链接路径：.local/retro")

    entry = dict(
        schema=1, at=datetime.now(timezone.utc).isoformat(),
        work=work, mode=effective_mode, task=task, outcome=outcome, reason=reason,
    )
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _open_safe_append(lock_path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with _open_safe_append(runs_path) as stream:
            stream.write(line)
    return entry


def summarize_runs(days, work=None):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    total = 0
    by_outcome, by_mode, reasons = Counter(), Counter(), Counter()
    runs_path = _runs_path()
    if (not runs_path.parent.parent.is_symlink() and not runs_path.parent.is_symlink()
            and runs_path.is_file() and not runs_path.is_symlink()):
        with runs_path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or not isinstance(ev.get("at"), str):
                    continue
                try:
                    at = datetime.fromisoformat(ev["at"].replace("Z", "+00:00"))
                    if at.tzinfo is None:
                        at = at.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if at < cutoff:
                    continue
                if work and ev.get("work") != work:
                    continue
                outcome, mode, reason = ev.get("outcome"), ev.get("mode"), ev.get("reason")
                if outcome not in RUN_OUTCOMES or mode not in RUN_MODES or reason not in RUN_REASONS:
                    continue
                total += 1
                by_outcome[outcome] += 1
                by_mode[mode] += 1
                if reason != "none":
                    reasons[reason] += 1
    return dict(
        total=total,
        by_outcome=dict(sorted(by_outcome.items())),
        by_mode=dict(sorted(by_mode.items())),
        top_reasons=[
            dict(reason=r, count=n)
            for r, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ],
    )


def _is_legacy_noise(cmd, ok, err_code, ev):
    if ok:
        return False
    if cmd == "doctor":
        return True
    if cmd == "task resolve" and err_code == "NOT_FOUND":
        return True
    if cmd == "verify record" and err_code == "INCOMPLETE":
        if ev.get("status") == "unknown":
            return True
        if (not ev.get("verify_status") and not ev.get("status") and not ev.get("task_id")
                and not ev.get("gaps") and not ev.get("reason")):
            return True
    return False


def summarize_events(days, work=None):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    errors, tool_err_counts, gate_block_counts, gaps = Counter(), Counter(), Counter(), Counter()
    by_category = Counter()
    gate_total = gate_passed = gate_tool_unavail = 0
    gate_ms = []
    gate_success_ms = []
    gate_by_repo = {}
    gate_success_by_repo = {}
    review_total = review_passed = review_blocked = review_resolved = review_limit_reached = 0
    task_revs = []
    task_by_level = {}
    task_by_pack = {}
    task_by_type = {}
    total = failures = tool_errors = gate_blocks = dev_test_failures = 0
    last_complete_seen = {}
    if EVENTS.is_file() and not EVENTS.is_symlink():
        with EVENTS.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or not isinstance(ev.get("at"), str):
                    continue
                try:
                    at = datetime.fromisoformat(ev["at"].replace("Z", "+00:00"))
                    if at.tzinfo is None:
                        at = at.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if at < cutoff:
                    continue
                if work and ev.get("work") != work:
                    continue
                cmd = ev.get("cmd") or "unknown"
                ok = bool(ev.get("ok"))
                err_code = ev.get("error") or "UNKNOWN"
                if _is_legacy_noise(cmd, ok, err_code, ev):
                    continue
                ev_ts = at.timestamp()
                if cmd == "task complete" and ok:
                    rev_key = (ev.get("work"), ev.get("task_id"), ev.get("rev"))
                    prev_ts = last_complete_seen.get(rev_key)
                    if prev_ts is not None and abs(ev_ts - prev_ts) <= 5.0:
                        continue
                    last_complete_seen[rev_key] = ev_ts
                total += 1
                if not ok:
                    failures += 1
                    errors[(cmd, err_code)] += 1
                    cat = ev.get("category")
                    is_dev_test = cmd == "env test" and err_code == "INCOMPLETE"
                    if is_dev_test:
                        cat = "dev_test"
                    elif not isinstance(cat, str) or not cat:
                        if err_code == "UNAVAILABLE":
                            cat = "tool_unavailable"
                        elif cmd in EXPECTED_GATE_BLOCK_CMDS and err_code == "INCOMPLETE":
                            cat = "expected_gate"
                        else:
                            cat = "tool_error"
                    by_category[cat] += 1
                    if is_dev_test:
                        dev_test_failures += 1
                    elif cmd in EXPECTED_GATE_BLOCK_CMDS and err_code == "INCOMPLETE":
                        gate_blocks += 1
                        gate_block_counts[(cmd, err_code)] += 1
                    else:
                        tool_errors += 1
                        tool_err_counts[(cmd, err_code)] += 1
                    for g in (ev.get("gaps") or ()):
                        if isinstance(g, str) and g:
                            gaps[g] += 1
                if cmd == "gate run":
                    non_test_gate_err = (
                        not ok and (
                            err_code != "INCOMPLETE"
                            or ev.get("category") in ("tool_unavailable", "cli_misuse", "tool_error")
                        )
                    )
                    if non_test_gate_err:
                        gate_tool_unavail += 1
                    else:
                        gate_total += 1
                        if ok:
                            gate_passed += 1
                        ms = ev.get("duration_ms")
                        if isinstance(ms, (int, float)) and ms >= 0:
                            gate_ms.append(ms)
                            if ok:
                                gate_success_ms.append(ms)
                        repo = ev.get("repo") or "unknown"
                        bucket = gate_by_repo.setdefault(repo, [0, 0])
                        bucket[0] += 1
                        if ok:
                            bucket[1] += 1
                            if isinstance(ms, (int, float)) and ms >= 0:
                                gate_success_by_repo.setdefault(repo, []).append(ms)
                elif cmd == "task complete" and ok:
                    rev = ev.get("rev")
                    if isinstance(rev, int) and rev > 0:
                        task_revs.append(rev)
                        lvl = ev.get("level") if isinstance(ev.get("level"), str) and ev.get("level") else "unknown"
                        task_by_level.setdefault(lvl, []).append(rev)
                        pk = ev.get("pack") if isinstance(ev.get("pack"), str) and ev.get("pack") else "unknown"
                        task_by_pack.setdefault(pk, []).append(rev)
                        tt = ev.get("task_type") if isinstance(ev.get("task_type"), str) and ev.get("task_type") else "unknown"
                        task_by_type.setdefault(tt, []).append(rev)
                if ok and ev.get("verdict") in ("pass", "blocked"):
                    review_total += 1
                    if ev["verdict"] == "pass":
                        review_passed += 1
                    else:
                        review_blocked += 1
                    if ev.get("resolved"):
                        review_resolved += 1
                    if ev.get("rework_limit_reached"):
                        review_limit_reached += 1
    return dict(
        window_days=days,
        work=work,
        total_events=total,
        failures=failures,
        tool_errors=tool_errors,
        gate_blocks=gate_blocks,
        dev_test_failures=dev_test_failures,
        failures_by_category=dict(sorted(by_category.items())),
        top_errors=[dict(cmd=c, error=e, count=n) for (c, e), n in errors.most_common(10)],
        top_tool_errors=[dict(cmd=c, error=e, count=n) for (c, e), n in tool_err_counts.most_common(10)],
        top_gate_blocks=[dict(cmd=c, error=e, count=n) for (c, e), n in gate_block_counts.most_common(10)],
        top_gaps=[dict(gap=g, count=n) for g, n in gaps.most_common(10)],
        gate_runs=dict(
            total=gate_total,
            passed=gate_passed,
            failed=gate_total - gate_passed,
            tool_unavailable=gate_tool_unavail,
            pass_rate=round(gate_passed / gate_total, 4) if gate_total else None,
            avg_duration_s=round((sum(gate_ms) / len(gate_ms)) / 1000, 2) if gate_ms else None,
            avg_success_duration_s=round((sum(gate_success_ms) / len(gate_success_ms)) / 1000, 2) if gate_success_ms else None,
            by_repo={
                repo: dict(
                    total=t, passed=p, failed=t - p, pass_rate=round(p / t, 4),
                    avg_success_duration_s=(
                        round((sum(gate_success_by_repo[repo]) / len(gate_success_by_repo[repo])) / 1000, 2)
                        if gate_success_by_repo.get(repo) else None
                    ),
                )
                for repo, (t, p) in sorted(gate_by_repo.items())
            },
        ),
        code_reviews=dict(
            total=review_total,
            passed=review_passed,
            blocked=review_blocked,
            resolved=review_resolved,
            block_rate=round(review_blocked / review_total, 4) if review_total else None,
            limit_reached=review_limit_reached,
        ),
        completed_tasks=dict(
            total=len(task_revs),
            avg_rev=round(sum(task_revs) / len(task_revs), 2) if task_revs else None,
            by_level={
                lvl: dict(count=len(revs), avg_rev=round(sum(revs) / len(revs), 2))
                for lvl, revs in sorted(task_by_level.items())
            },
            by_pack={
                pk: dict(count=len(revs), avg_rev=round(sum(revs) / len(revs), 2))
                for pk, revs in sorted(task_by_pack.items())
            },
            by_type={
                tt: dict(count=len(revs), avg_rev=round(sum(revs) / len(revs), 2))
                for tt, revs in sorted(task_by_type.items())
            },
        ),
        autonomy_runs=summarize_runs(days, work),
    )


def _count_open_feedback(work=None):
    """纯只读统计当前 Work 下未处理反馈数（不写盘，异常时静默返回 0）。"""
    if not isinstance(work, str) or not _WORK_RE.fullmatch(work) or len(work) > 64:
        return 0
    root = QUEUE.parents[2]
    fb_dir = root / "work" / work / "feedback"
    if not fb_dir.is_dir() or fb_dir.is_symlink():
        return 0
    count = 0
    try:
        for fp in fb_dir.glob("FB-*.md"):
            if fp.is_symlink() or not fp.is_file():
                continue
            raw = fp.read_text(encoding="utf-8", errors="replace")
            head, sep, _ = raw.partition("\n---\n")
            if not sep or not head.startswith("---\n"):
                continue
            meta = json.loads(head[4:])
            if isinstance(meta, dict) and meta.get("status") == "open":
                count += 1
    except (OSError, ValueError):
        return count
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    commands.add_parser("pending").add_argument("--all", action="store_true")
    commands.add_parser("reviewed").add_argument("tokens", nargs="+")
    commands.add_parser("remind")
    st = commands.add_parser("stats")
    st.add_argument("--days", type=int, default=14)
    st.add_argument("--work")
    rl = commands.add_parser("run-log")
    rl.add_argument("--work", default=os.getenv("WF_WORK"))
    rl.add_argument("--outcome", required=True, choices=RUN_OUTCOMES)
    rl.add_argument("--reason", required=True, choices=RUN_REASONS)
    rl.add_argument("--task")
    rl.add_argument("--mode", choices=RUN_MODES)
    args = parser.parse_args()

    # 读日志不占用写锁。只有最新版本仍与快照一致时才更新提醒状态。
    if args.action == "pending":
        for cid, row in load().items():
            state = input_state(row)
            eligible = state == "yes"
            if eligible or args.all:
                kind = "worker" if state == "worker" else ("main" if eligible else row.get("kind", "unknown"))
                print(json.dumps(dict(row, conversation_id=cid, eligible=eligible, kind=kind), ensure_ascii=False))
        return
    if args.action == "stats":
        if args.days <= 0:
            sys.exit("--days 必须是正整数。")
        print(json.dumps(summarize_events(args.days, args.work), ensure_ascii=False))
        return
    if args.action == "run-log":
        try:
            entry = record_run(args.work, args.outcome, args.reason, mode=args.mode, task=args.task)
        except (ValueError, OSError) as exc:
            sys.exit(str(exc))
        print(json.dumps(entry, ensure_ascii=False))
        return
    prunable = set()
    if args.action == "reviewed":
        prunable = {r["review_token"] for r in load().values() if input_state(r) in ("no", "worker")}
    elif args.action == "remind":
        snapshot = {r["review_token"] for r in load().values() if has_user_input(r)}
        if len(snapshot) < REMIND_AFTER:
            return
    elif args.action is None:
        event = json.load(sys.stdin)

    QUEUE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with QUEUE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = load()
        if args.action == "reviewed":
            review(rows, set(args.tokens), prunable)
        elif args.action == "remind":
            current = [r for r in rows.values() if r["review_token"] in snapshot]
            fresh = [r for r in current if not r["reminded"]]
            if len(fresh) >= REMIND_AFTER:
                for row in fresh:
                    row["reminded"] = True
                save(rows)
                open_fb = _count_open_feedback(os.getenv("WF_WORK") or None)
                fb_note = f"、{open_fb} 条未处理反馈" if open_fb else ""
                print(f"有 {len(current)} 个会话待复盘{fb_note}，建议抽空复盘 Home Repo。")
        else:
            register(rows, event)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        # Stop 不因输入异常、磁盘故障或索引损坏而阻塞主任务。
        try:
            main()
        except Exception:
            print("未能登记会话，请检查 Stop 输入和本地复盘索引。", file=sys.stderr)
        print('{"decision":"allow"}')
    else:
        main()
