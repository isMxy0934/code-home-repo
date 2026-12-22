"""通用本地操作调度器（status / retro / doctor）与扩展命令分发桥。"""
import json
import os
import re
import sys

from . import diagnostics, registry
from .core import ROOT, Error, require, safe

CORE_ACTIONS = {"retro": ("pending", "reviewed", "remind", "stats")}
CORE_TOOLS = {"status": "status.sh", "retro": "retro.py", "doctor": "doctor.py"}


def tree_flags(works):
    flags = set()
    for ext in registry.cli_extensions():
        fn = ext.get("tree_flags")
        if fn:
            flags.update(fn(works))
    return sorted(flags)


def register(groups, group, env, flags):
    groups.add_parser("status", help="检查当前工作空间的状态")
    sub = group("retro", "本机复盘队列")
    for action in CORE_ACTIONS["retro"]:
        q = sub.add_parser(action)
        q.add_argument("--dry-run", action="store_true", help="仅校验调用参数，不启动外部工具")
        if action == "reviewed":
            q.add_argument("tokens", nargs="+")
        if action == "pending":
            q.add_argument("--all", action="store_true")
        if action == "stats":
            q.add_argument("--days", type=int, default=14, help="统计最近 N 天的脱敏执行事件（默认 14 天）")
            q.add_argument("--all", action="store_true", help="聚合全部 Work 的统计事件")
    for ext in registry.cli_extensions():
        fn = ext.get("register_groups")
        if fn:
            fn(groups, group, env, flags)


def bound(a):
    return any(ext.get("bound") and ext["bound"](a) for ext in registry.cli_extensions())


def handles(a):
    if a.group == "status" or a.action in CORE_ACTIONS.get(a.group, ()):
        return True
    return any(ext.get("handles") and ext["handles"](a) for ext in registry.cli_extensions())


def run(a, ws, work):
    for ext in registry.cli_extensions():
        if ext.get("handles") and ext["handles"](a):
            return ext["run"](a, ws, work)
    kind, action = a.group, a.action
    label = action or kind
    if label not in ("status", "pending", "stats", "doctor"):
        require(work["status"] == "active", "已归档 Work 只读。", "READ_ONLY")
    args = [action] if action else []
    script = safe(ROOT / "scripts" / CORE_TOOLS[kind])
    if action == "reviewed":
        require(all(re.fullmatch("[a-f0-9]{32}", token) for token in a.tokens), "审阅凭据格式错误。")
        args.extend(a.tokens)
    elif action == "stats":
        require(a.days > 0, "--days 必须是正整数。")
        args.extend(["--days", str(a.days)])
        if not getattr(a, "all", False):
            args.extend(["--work", work["name"]])
    elif kind == "doctor":
        args = ["--json"] + [f"--{k}" for k in ("local", "strict") if getattr(a, k)]
    elif getattr(a, "all", False):
        args.append("--all")
    result = dict(operation=kind, action=action, repo=None)
    if getattr(a, "dry_run", False):
        return result
    require(script.is_file(), "本机没有对应的执行工具。", "UNAVAILABLE")
    command = ([sys.executable, "-B"] if script.suffix == ".py" else ["bash"]) + [script, *args]
    env = dict(os.environ, WF_WORK=work["name"], WF_ALIASES=json.dumps(work["repos"]), WF_SUMMARY="1")
    code, output, stderr = diagnostics.invoke(command, env, kind)
    if kind == "doctor" and output:
        report = json.loads(output)
        require(not code, "项目自检未通过。", "INCOMPLETE", report=report)
        return report
    if code:
        message, details = diagnostics.explain(output[-65536:] + "\n" + stderr)
        raise Error("INCOMPLETE", message, operation=kind, action=action, exit_code=code, details=details)
    if action == "pending":
        return [json.loads(line) for line in output.splitlines()]
    if action == "stats":
        return json.loads(output)
    result["summary"] = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return result
