#!/usr/bin/env python3
"""Stop 登记待复盘会话。命令行查询、确认本轮审阅或领取收尾提醒。"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import fcntl
import json
import secrets
import sys
import tempfile
from pathlib import Path

QUEUE = Path(__file__).resolve().parents[1] / ".local/retro/pending.json"
EVENTS = QUEUE.parent / "events.jsonl"
REMIND_AFTER = 10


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


def register(rows, event):
    cid, path = event["conversationId"], event["transcriptPath"]
    if not all(isinstance(x, str) and x.strip() for x in (cid, path)):
        return
    if event.get("isSubagent") or event.get("parentConversationId"):
        return
    row = rows.setdefault(cid, {"turns": 0, "reminded": False, "has_input": False})
    row.update(transcript_path=path, turns=row["turns"] + 1, review_token=secrets.token_hex(16))
    if (event.get("lastUserInput") or "").strip():
        row["has_input"] = True
    save(rows)


def input_state(row):
    """判定会话是否有用户输入：'yes' 有输入，'no' 已确认无输入，'unknown' 无法确认。"""
    raw = row.get("transcript_path")
    if not isinstance(raw, str) or not raw:
        return "unknown"
    path = Path(raw)
    try:
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or not path.stat().st_size:
            return "unknown"
        if row.get("has_input"):
            return "yes"
        # 未提供最后一句时，只认日志中明确的用户事件，不凭正文猜测。
        if path.suffix != ".jsonl":
            return "unknown"
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "USER_INPUT":
                    return "yes"
        return "no"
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
        pruned = [cid for cid, row in rows.items() if not row.get("has_input") and row["review_token"] in prunable]
        for cid in pruned:
            del rows[cid]
        save(rows)
    if pruned:
        print(f"已复盘 {len(selected)} 个会话，已清理 {len(pruned)} 条已确认无输入条目。")
    else:
        print(f"已复盘 {len(selected)} 个会话。")
    if len(selected) != len(tokens):
        sys.exit("部分版本已变化或已处理。请重新检查待审列表，读完新增内容后再确认。")


def summarize_events(days, work=None):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    errors, gaps = Counter(), Counter()
    gate_total = gate_passed = 0
    gate_ms = []
    gate_by_repo = {}
    task_revs = []
    task_by_level = {}
    task_by_pack = {}
    task_by_type = {}
    total = failures = 0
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
                total += 1
                cmd = ev.get("cmd") or "unknown"
                ok = bool(ev.get("ok"))
                if not ok:
                    failures += 1
                    errors[(cmd, ev.get("error") or "UNKNOWN")] += 1
                    for g in ev.get("gaps") or ():
                        if isinstance(g, str) and g:
                            gaps[g] += 1
                if cmd == "gate run":
                    gate_total += 1
                    if ok:
                        gate_passed += 1
                    ms = ev.get("duration_ms")
                    if isinstance(ms, (int, float)) and ms >= 0:
                        gate_ms.append(ms)
                    repo = ev.get("repo") or "unknown"
                    bucket = gate_by_repo.setdefault(repo, [0, 0])
                    bucket[0] += 1
                    if ok:
                        bucket[1] += 1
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
    return dict(
        window_days=days,
        work=work,
        total_events=total,
        failures=failures,
        top_errors=[dict(cmd=c, error=e, count=n) for (c, e), n in errors.most_common(10)],
        top_gaps=[dict(gap=g, count=n) for g, n in gaps.most_common(10)],
        gate_runs=dict(
            total=gate_total,
            passed=gate_passed,
            failed=gate_total - gate_passed,
            pass_rate=round(gate_passed / gate_total, 4) if gate_total else None,
            avg_duration_s=round((sum(gate_ms) / len(gate_ms)) / 1000, 2) if gate_ms else None,
            by_repo={
                repo: dict(total=t, passed=p, failed=t - p, pass_rate=round(p / t, 4))
                for repo, (t, p) in sorted(gate_by_repo.items())
            },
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
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    commands.add_parser("pending").add_argument("--all", action="store_true")
    commands.add_parser("reviewed").add_argument("tokens", nargs="+")
    commands.add_parser("remind")
    st = commands.add_parser("stats")
    st.add_argument("--days", type=int, default=14)
    st.add_argument("--work")
    args = parser.parse_args()

    # 读日志不占用写锁。只有最新版本仍与快照一致时才更新提醒状态。
    if args.action == "pending":
        for cid, row in load().items():
            eligible = has_user_input(row)
            if eligible or args.all:
                print(json.dumps(dict(row, conversation_id=cid, eligible=eligible), ensure_ascii=False))
        return
    if args.action == "stats":
        if args.days <= 0:
            sys.exit("--days 必须是正整数。")
        print(json.dumps(summarize_events(args.days, args.work), ensure_ascii=False))
        return
    prunable = set()
    if args.action == "reviewed":
        prunable = {r["review_token"] for r in load().values() if input_state(r) == "no"}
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
                print(f"有 {len(current)} 个会话待复盘，建议抽空复盘 Home Repo。")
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
