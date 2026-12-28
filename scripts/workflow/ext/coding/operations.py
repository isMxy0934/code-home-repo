"""Coding 扩展运维子命令：gate、worktree 与 env（start/stop/clear/test）。"""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from ... import diagnostics
from ...core import ROOT, Error, brief, require, safe

ACTIONS = {
    "gate": ("run", "check", "push", "land"),
    "worktree": ("list", "add", "remove", "prune"),
    "env": ("start", "stop", "clear", "test"),
}
TOOLS = {"gate": "gate.py", "worktree": "worktree.sh"}


def tree_flags(works):
    """已登记的工作树参数可以用作单仓和跨仓命令的快捷选项。"""
    return sorted({entry["treeArg"] for work in works for entry in work.get("env", {}).values()
                   if isinstance(entry, dict) and isinstance(entry.get("treeArg"), str)
                   and re.fullmatch(r"--[a-z][a-z0-9-]*", entry["treeArg"])
                   and entry["treeArg"] not in ("--tree", "--help", "--dry-run", "--skip-seed", "--work", "--json")})


def register(groups, group, env, flags):
    for name, actions in ACTIONS.items():
        sub = env if name == "env" else group(name, {"gate": "[coding] 测试与推送门禁", "worktree": "[coding] 独立工作树"}[name])
        for action in actions:
            q = sub.add_parser(action)
            q.add_argument("--dry-run", action="store_true", help="仅校验调用参数，不启动外部工具")
            if name == "gate" or action in ("add", "test"):
                q.add_argument("--task", help="任务编号，默认使用 WF_TASK 或按分支匹配")
            if name == "gate" and action == "run":
                q.add_argument("--review", choices=["pass", "blocked"], help="本次被测版本的代码审查结论")
                q.add_argument("--reviewer", help="独立审查会话标识（配合 --review 必填）")
                q.add_argument("--review-of", help="派发审查时的目标 binding_id（配合 --review 必填）")
            if name == "worktree" and action == "list":
                opt = q.add_mutually_exclusive_group()
                opt.add_argument("alias", nargs="?")
                opt.add_argument("--all", action="store_true")
                continue
            q.add_argument("alias")
            if name == "gate" or action == "test":
                q.add_argument("tree")
            if action == "push":
                q.add_argument("--target")
            if action in ("add", "remove"):
                q.add_argument("target", help="新分支名" if action == "add" else "工作树路径")
            if action in ("start", "stop", "clear"):
                q.add_argument("--tree", action="append", default=[], metavar="[ALIAS=]PATH",
                               help="指定工作树。跨仓时每个成员传一次 ALIAS=PATH。")
                for flag in flags:
                    q.add_argument(flag, dest="tree:" + flag, action="append", metavar="PATH")
                if action == "start":
                    q.add_argument("--skip-seed", action="store_true")
            if action in ("run", "test"):
                for key in ("module", "it-module", "feature", "fork-count"):
                    q.add_argument("--" + key)
                for flag in ("offline", "full-compile", "clean", "fresh-db"):
                    q.add_argument("--" + flag, action="store_true")
                if action == "test":
                    q.add_argument("--pattern")
                    mode = q.add_mutually_exclusive_group()
                    mode.add_argument("--unit-only", action="store_true")
                    mode.add_argument("--it-only", action="store_true")
                elif action == "run":
                    q.add_argument("--unit-only", action="store_true")


def bound(a):
    return a.group == "gate" or (a.group, a.action) in (("worktree", "add"), ("env", "test"))


def handles(a):
    return a.action in ACTIONS.get(a.group, ())


def test_options(a):
    args = []
    for key, pattern in (("module", r"[A-Za-z_]\w*([.,][A-Za-z_]\w*)*"),
                         ("it_module", r"[A-Za-z_]\w*([.,][A-Za-z_]\w*)*"),
                         ("feature", r"[a-zA-Z0-9_-]+"), ("fork_count", r"[1-9]\d*"),
                         ("pattern", r"[\w.*#$,?]+")):
        value = getattr(a, key, None)
        if value is not None:
            require(re.fullmatch(pattern, value) and not value.startswith("-"), "测试范围或参数无效。")
            args.extend(["--" + key.replace("_", "-"), value])
    for key in ("offline", "full_compile", "clean", "fresh_db", "unit_only", "it_only"):
        if getattr(a, key, False):
            args.append("--" + key.replace("_", "-"))
    return args


def tree_path(path, repo, preview):
    require(path and not path.startswith("-") and "\0" not in path, "无效工作树路径。")
    tree = Path(path).resolve()
    if not preview:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", repo["path"], "worktree",
             "list", "--porcelain", "-z"],
            capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
        )
        if proc.returncode:
            detail = diagnostics.sanitize_stderr(proc.stderr)
            raise Error("UNAVAILABLE", f"git 执行失败（exit={proc.returncode}）：{detail or '无法读取仓库工作树列表。'}",
                        git_exit=proc.returncode, detail=detail)
        require(tree.is_dir() and
                b"worktree " + os.fsencode(tree) in proc.stdout.split(b"\0"),
                "路径不属于目标仓库的工作树。", "UNAVAILABLE")
    return str(tree)


def environment(a, ws, work, repo, cross):
    config = work.get("env", {})
    root = ROOT / "work" / work["name"] / "env"
    require(not cross or a.action in ("start", "stop"), "跨仓环境仅支持启停。")
    folder = root / "cross-repo" if cross else root / repo["name"] / "local"
    selected = config.get("cross-repo", {}).get("members", []) if cross else [repo["alias"]]
    require(isinstance(selected, list) and selected and len(set(selected)) == len(selected),
            "请配置有效的跨仓环境成员。", "REPO_NOT_FOUND")
    args, urls, paths, flags = [], {}, {}, {}
    for key in selected:
        target = ws.repo(key, work)
        require(target["alias"] == key and target["mode"] == "active", "环境必须使用主力仓别名。", "READ_ONLY")
        entry = config.get(key, {})
        flag = entry.get("treeArg", "--" + key if cross else "--tree")
        require(isinstance(flag, str) and re.fullmatch(r"--[a-z][a-z0-9-]*", flag)
                and flag not in ("--skip-seed", "--help", "--dry-run", "--work", "--json")
                and flag not in flags, "工作树参数无效或重复。", "INVALID_DATA")
        flags[flag] = key
        if "url" in entry:
            url = entry["url"]
            match = re.fullmatch(r"https?://(?:localhost|127[.]0[.]0[.]1):([0-9]{1,5})(?:/[a-zA-Z0-9_./-]*)?", url)
            require(match and 0 < int(match[1]) <= 65535, "仅允许无凭据的本机入口。", "INVALID_DATA")
            urls[key] = dict(url=url, port=int(match[1]))
    if a.action == "test":
        paths[repo["alias"]] = a.tree
    else:
        for value in a.tree:
            key, _, path = value.partition("=") if cross else (repo["alias"], "", value)
            require(key in selected and path and key not in paths, "工作树参数重复或与目标仓库不匹配。")
            paths[key] = path
        for name, values in vars(a).items():
            if name.startswith("tree:") and values:
                key = flags.get(name[5:])
                require(key and key not in paths and len(values) == 1, "环境参数重复或与仓库不一致。")
                paths[key] = values[0]
    for flag, key in flags.items():
        target = ws.repo(key, work)
        args.extend([flag, tree_path(paths.get(key, target["path"]), target, a.dry_run)])
    if getattr(a, "skip_seed", False):
        require(cross, "仅跨仓启动允许跳过初始化。")
        args.append("--skip-seed")
    if a.action == "test":
        args.extend(test_options(a))
    return safe(folder / (a.action + ".sh")), args, urls


def run(a, ws, work):
    kind, action = a.group, a.action
    if action not in ("list", "check"):
        require(work["status"] == "active", "已归档 Work 只读。", "READ_ONLY")
    alias = getattr(a, "alias", None)
    cross = kind == "env" and alias == "cross-repo"
    repo = ws.repo(alias, work) if alias is not None and not cross else None
    if repo and action != "list":
        require(repo["mode"] == "active", "参考仓仅支持查询。", "READ_ONLY")
    args = [action] if action else []
    if kind == "env":
        script, args, urls = environment(a, ws, work, repo, cross)
    else:
        script = safe(ROOT / "scripts" / TOOLS[kind])
        if repo:
            args.append(repo["alias"])
        if kind == "gate":
            args.append(tree_path(a.tree, repo, a.dry_run))
            if action == "run":
                args.extend(test_options(a))
            elif action == "push" and a.target is not None:
                require(re.fullmatch(r"[\w][\w./-]*", a.target), "推送目标格式错误。")
                args.extend(["--target", a.target])
        elif kind == "worktree" and action in ("add", "remove"):
            require(a.target and not a.target.startswith("-"), "无效分支或路径。")
            args.append(a.target)
        elif getattr(a, "all", False):
            args.append("--all")
    if kind == "gate" and action == "run" and not a.dry_run:
        fd = os.open(Path(a.tree).resolve(), os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Error("CONFLICT", "该工作树已有门禁正在执行。") from None
            return invoke_tool(a, ws, work, repo, script, args)
        finally:
            os.close(fd)
    return invoke_tool(a, ws, work, repo, script, args, urls if kind == "env" else None)


def invoke_tool(a, ws, work, repo, script, args, urls=None):
    from . import delivery
    kind, action, alias = a.group, a.action, getattr(a, "alias", None)
    result = dict(operation=kind, action=action, repo=alias)
    if bound(a):
        tree = str(Path(a.tree).resolve()) if kind != "worktree" else None
        task, branch, pin = delivery.prepare(a, ws, work, repo, tree)
        result["task"] = brief(task)
        if kind == "gate" and action == "land" and "target_branch" in pin:
            result["target_branch"] = pin["target_branch"]
    if a.dry_run:
        return result
    require(script.is_file(), "本机没有对应的执行工具。", "UNAVAILABLE")
    command = ([sys.executable, "-B"] if script.suffix == ".py" else ["bash"]) + [script, *args]
    env = dict(os.environ, WF_WORK=work["name"], WF_ALIASES=json.dumps(work["repos"]), WF_SUMMARY="1")
    for var in ("HOME_TEST_RESULTS", "HOME_TEST_TREE", "CORE_DIR", "ADMIN_DIR"):
        env.pop(var, None)
    for key in tuple(env):
        if key.startswith("WF_GATE_"):
            env.pop(key)
    if kind == "gate":
        env.update(WF_GATE_TASK=task["id"], WF_GATE_BRANCH=branch, WF_GATE_LEVEL=task.get("level") or "standard")
        env.update({"WF_GATE_" + key.upper(): value for key, value in pin.items()})
    code, output, stderr = diagnostics.invoke(command, env, kind)
    if code:
        if kind == "gate" and action == "run":
            delivery.mark_recheck_failed(work, task, repo["alias"])
        message, details = diagnostics.explain(output[-65536:] + "\n" + stderr)
        if details.get("reason") == "GIT_FAILED" and stderr:
            details["stderr"] = diagnostics.sanitize_stderr(stderr)
        raise Error("INCOMPLETE", message, operation=kind, action=action, exit_code=code, details=details)
    if kind == "worktree" and action == "add":
        delivery.attach(work, task, repo, branch, None, pin, result, None)
    elif kind == "env" and action == "start":
        result["endpoints"] = urls
    elif kind == "gate":
        require(output, "门禁缺少执行摘要。", "INVALID_DATA")
        proof = json.loads(output.splitlines()[-1])
        require(isinstance(proof, dict) and set(proof) == {"sha", "passed", "time"},
                "门禁返回了无效摘要。", "INVALID_DATA")
        result.update(proof)
        if action == "run":
            try:
                delivery.attach(work, task, repo, branch, tree, pin, result, a.review,
                                reviewer_id=a.reviewer, review_of=a.review_of, args=a)
            except BaseException:
                try:
                    delivery.mark_recheck_failed(work, task, repo["alias"])
                except Error:
                    pass
                raise
    elif action == "list":
        result["summary"] = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return result
