"""本地脱敏执行信号遥测：静默写入 .local/retro/events.jsonl 供 wf retro stats 复盘统计。"""
import fcntl
import re

from . import core
from .core import encode, now

_TASK_ID_RE = re.compile(r"TASK-[a-f0-9]{12}")
_EXPECTED_GATE_CMDS = frozenset(("task check", "task complete", "gate run", "verify record"))
_TEST_FAIL_REASONS = frozenset(("TEST_FAILED", "COMPILE_FAILED", "NO_TESTS"))
_CLI_MISUSE_CODES = frozenset(("INVALID_INPUT", "AMBIGUOUS", "NOT_FOUND", "TASK_REQUIRED"))


def sanitize_gaps(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, str) or not item:
            continue
        # 去掉仓库名或 CASE/Task ID 前缀，仅保留固定缺口类别名
        kind = item.rsplit(":", 1)[-1]
        if kind and all(c.isalnum() or c == "_" for c in kind):
            out.append(kind)
    return sorted(set(out))


def _extract_task_id(args, result):
    candidates = []
    res_obj = result.get("result")
    if isinstance(res_obj, dict):
        if res_obj.get("kind") == "task" and isinstance(res_obj.get("id"), str):
            candidates.append(res_obj["id"])
        if isinstance(res_obj.get("task"), str):
            candidates.append(res_obj["task"])
        elif isinstance(res_obj.get("task"), dict) and isinstance(res_obj["task"].get("id"), str):
            candidates.append(res_obj["task"]["id"])
    for attr in ("task", "id"):
        val = getattr(args, attr, None)
        if isinstance(val, str):
            candidates.append(val)
    for raw in candidates:
        if _TASK_ID_RE.fullmatch(raw):
            return raw
    return None


def _failure_category(cmd, err_code, reason):
    if err_code == "UNAVAILABLE":
        return "tool_unavailable"
    if cmd == "env test" and err_code == "INCOMPLETE":
        return "dev_test"
    if cmd == "gate run" and reason in _TEST_FAIL_REASONS:
        return "test_fail"
    if err_code in _CLI_MISUSE_CODES:
        return "cli_misuse"
    if cmd in _EXPECTED_GATE_CMDS and err_code == "INCOMPLETE":
        return "expected_gate"
    return "tool_error"


def record_telemetry(args, result, duration_ms, pack=None):
    """静默记录脱敏的执行信号供 wf retro stats 统计，绝不阻塞主命令。"""
    if args is None or args.dry_run or args.group in ("retro", "doctor"):
        return
    cmd = f"{args.group} {args.action}".strip() if args.action else args.group
    ok = bool(result.get("ok"))
    is_gate_run = args.group == "gate" and args.action == "run"
    is_env_test = args.group == "env" and args.action == "test"
    is_task_complete = args.group == "task" and args.action == "complete"
    is_waive = args.group == "task" and args.action == "advance" and bool(getattr(args, "waive_review", None))
    is_review = (
        (args.group == "task" and args.action in ("advance", "complete") and bool(getattr(args, "review", None)))
        or (is_gate_run and bool(getattr(args, "review", None)))
        or is_waive
    )
    if ok and not (is_gate_run or is_task_complete or is_review):
        return
    res_obj = result.get("result")
    if (ok and isinstance(res_obj, dict)
            and (res_obj.get("replayed") or res_obj.get("unchanged"))):
        if is_task_complete or (is_review and not is_gate_run):
            return
    event = dict(at=now(), work=result.get("work"), cmd=cmd, ok=ok, duration_ms=duration_ms)
    if pack:
        event["pack"] = pack
    task_id = _extract_task_id(args, result)
    if task_id:
        event["task_id"] = task_id
    if not ok:
        err = result.get("error") or {}
        err_code = err.get("code") or "UNKNOWN"
        # 常规只读查重未命中与观测留痕型 verify record（unknown）不计入失败遥测。
        if cmd == "task resolve" and err_code == "NOT_FOUND":
            return
        if (cmd == "verify record" and err_code == "INCOMPLETE"
                and isinstance(res_obj, dict)
                and res_obj.get("status") == "unknown"):
            return
        event["error"] = err_code
        details = err.get("details") if isinstance(err.get("details"), dict) else {}
        reason = details.get("reason") if isinstance(details.get("reason"), str) else err.get("reason")
        valid_reason = (
            reason if isinstance(reason, str) and 2 <= len(reason) <= 64
            and all(c.isupper() or c.isdigit() or c == "_" for c in reason)
            else None
        )
        if valid_reason:
            event["reason"] = valid_reason
        event["category"] = _failure_category(cmd, err_code, valid_reason)
        if cmd == "verify record" and isinstance(res_obj, dict) and res_obj.get("status") in ("fail", "error"):
            event["verify_status"] = res_obj["status"]
        raw_gaps = err.get("gaps")
        if raw_gaps is None and isinstance(res_obj, dict):
            raw_gaps = res_obj.get("gaps")
        gaps = sanitize_gaps(raw_gaps)
        if gaps:
            event["gaps"] = gaps
    if (is_gate_run or is_env_test) and getattr(args, "alias", None):
        event["repo"] = args.alias
    if is_review:
        event["verdict"] = "waived" if is_waive else args.review
        if getattr(args, "resolve_review", None):
            event["resolved"] = True
        if is_waive:
            event["waived"] = True
        if ok and isinstance(res_obj, dict):
            lvl = res_obj.get("level") or (res_obj.get("task", {}).get("level") if isinstance(res_obj.get("task"), dict) else None)
            if lvl:
                event["level"] = lvl
            rr = getattr(args, "_review_rework_rounds", None)
            if isinstance(rr, int):
                event["rework_rounds"] = rr
            if getattr(args, "_review_limit_reached", False):
                event["rework_limit_reached"] = True
    if ok and is_task_complete and isinstance(res_obj, dict):
        if res_obj.get("level"):
            event["level"] = res_obj["level"]
        if res_obj.get("type"):
            event["task_type"] = res_obj["type"]
        if isinstance(res_obj.get("rev"), int):
            event["rev"] = res_obj["rev"]
    local_dir = core.ROOT / ".local"
    retro_dir = local_dir / "retro"
    path = retro_dir / "events.jsonl"
    lock_path = retro_dir / "events.lock"
    for p in (local_dir, retro_dir, path, lock_path):
        if p.is_symlink():
            return
    retro_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.stat().st_nlink != 1:
        return
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(encode(event) + "\n")
