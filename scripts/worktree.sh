#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

python3 -B - "$SCRIPT_DIR" "$REPO_ROOT" "$@" <<'PY'
from __future__ import annotations

import argparse
import json
import os
import tempfile
import re
import subprocess
import sys
from pathlib import Path

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"

script_dir = Path(sys.argv[1])
home_root = Path(sys.argv[2])
sys.path.insert(0, str(script_dir))
from project import (
    filter_work_repos,
    git_repos,
    is_no_repo_work,
    load_work_meta,
    manifest_path as resolve_manifest_path,
    work_name,
)

try:
    current_work = work_name(home_root)
    manifest_path = resolve_manifest_path(current_work, home_root)
except ValueError as exc:
    print(f"{RED}{exc}{RESET}", file=sys.stderr)
    sys.exit(1)
work_meta = load_work_meta(current_work, home_root)
no_repo_work = is_no_repo_work(work_meta)

if not manifest_path.exists():
    if no_repo_work:
        manifest = {"resources": []}
    else:
        print(f"{RED}Missing {manifest_path}. Follow the setup checklist in README.md to configure repos.{RESET}", file=sys.stderr)
        sys.exit(1)
else:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

repos = filter_work_repos(git_repos(manifest), work_meta)
REPOS_BY_ALIAS = {r["alias"]: r for r in repos if isinstance(r.get("alias"), str)}
REPOS_BY_NAME = {r["name"]: r for r in repos if isinstance(r.get("name"), str)}
WT_BASE = Path(manifest["worktreeBaseDir"]) if manifest.get("worktreeBaseDir") else None


def require_writable(repo: dict, allow_reference: bool) -> None:
    mode = repo.get("mode")
    if mode == "active" or (mode == "reference" and allow_reference):
        return
    sys.exit(f"{repo['alias']} 为只读仓或模式未知。仅明确获准修改参考仓时可加 --allow-reference。")


def resolve_repo(key: str) -> dict:
    if key in REPOS_BY_ALIAS:
        return REPOS_BY_ALIAS[key]
    if key in REPOS_BY_NAME:
        return REPOS_BY_NAME[key]
    if not repos:
        print(f"{YELLOW}当前 Work（{current_work}）未配置 Git 仓库，无法执行 worktree 操作。{RESET}", file=sys.stderr)
        sys.exit(1)
    print(f"{RED}Unknown repo alias/name: {key}{RESET}", file=sys.stderr)
    print(f"Available: {', '.join(REPOS_BY_ALIAS.keys())} (see {manifest_path})", file=sys.stderr)
    sys.exit(1)


def sanitize_branch(branch: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", branch).strip("-")


def validate_new_branch(branch: str, repo: dict) -> None:
    policy = repo.get("branchPolicy") or manifest.get("branchPolicy") or {}
    if not policy:
        return

    disallowed = policy.get("disallowedPrefixes") or []
    for prefix in disallowed:
        if branch.startswith(prefix):
            note = f"\nPolicy note: {policy['note']}" if policy.get("note") else ""
            print(
                f"{RED}Branch '{branch}' violates branchPolicy (disallowed prefix '{prefix}').{RESET}{note}\n"
                f"Pass --allow-branch-name to override intentionally.",
                file=sys.stderr,
            )
            sys.exit(1)

    if policy.get("style") == "kebab-case":
        body = branch
        quick_prefix = policy.get("quickDeployPrefix") or ""
        if quick_prefix and body.startswith(quick_prefix):
            body = body[len(quick_prefix):]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", body):
            note = f"\nPolicy note: {policy['note']}" if policy.get("note") else ""
            print(
                f"{RED}Branch '{branch}' violates branchPolicy (expected lowercase kebab-case"
                f"{f', optional prefix {quick_prefix!r}' if quick_prefix else ''}).{RESET}{note}\n"
                f"Pass --allow-branch-name to override intentionally.",
                file=sys.stderr,
            )
            sys.exit(1)


def run_git(repo_path: Path, git_args: list[str], capture: bool = False, *, remote: bool = False) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if remote:
        env["GIT_TERMINAL_PROMPT"] = "0"
        if env.get("GIT_CONFIG_GLOBAL") == "/dev/null":
            env.pop("GIT_CONFIG_GLOBAL", None)
        if env.get("GIT_CONFIG_NOSYSTEM") == "1":
            env.pop("GIT_CONFIG_NOSYSTEM", None)
    else:
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return subprocess.run(
        ["git", "-C", str(repo_path), *git_args],
        capture_output=capture,
        text=True,
        env=env,
    )


def default_targets(include_all: bool) -> list[dict]:
    if include_all:
        return repos
    return [r for r in repos if r.get("mode") == "active"]


def cmd_list(target_alias: str | None, include_all: bool = False) -> None:
    if not repos:
        if target_alias:
            resolve_repo(target_alias)
        if no_repo_work:
            print(f"{YELLOW}当前 Work（{current_work}）未配置 Git 仓库，无可用 worktree。{RESET}")
            return
        print(f"{RED}No repositories configured in {manifest_path}. Follow the setup checklist in README.md.{RESET}", file=sys.stderr)
        sys.exit(1)
    targets = [resolve_repo(target_alias)] if target_alias else default_targets(include_all)
    failed_code = 0
    for r in targets:
        p = Path(r["path"])
        mode_tag = "" if r.get("mode") == "active" else f" {YELLOW}[ref]{RESET}"
        print(f"{BOLD}{CYAN}[{r['alias']}]{RESET} {BOLD}{r['name']}{RESET}{mode_tag}")
        if not p.exists():
            print(f"  {RED}(missing at {p}; check {manifest_path} or clone {r.get('remote', '')}){RESET}\n")
            continue
        res = run_git(p, ["worktree", "list"], capture=True)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").strip()
            print(f"{RED}git worktree list failed for {r['alias']} (exit={res.returncode}): {err_msg}{RESET}", file=sys.stderr)
            failed_code = res.returncode
            continue
        for line in res.stdout.splitlines():
            if "prunable" in line:
                print(f"  {YELLOW}{line}{RESET}")
            else:
                print(f"  {line}")
        print()
    if failed_code:
        sys.exit(failed_code)


def closed_loop_target_branch(repo: dict) -> str | None:
    wf_file = home_root / "work" / current_work / "config" / "workflow.json"
    if not wf_file.exists() and not wf_file.is_symlink():
        return None
    from workflow import core as wf_core, packs as wf_packs
    try:
        _, target = wf_packs.effective_base_ref({**work_meta, "name": current_work}, repo, root=home_root)
        return target
    except (wf_core.Error, OSError, ValueError) as exc:
        sys.exit(f"工作流自治配置无效，已中止创建工作树：{exc}")


def cmd_add(
    alias: str,
    branch: str,
    base_ref: str | None,
    allow_reference: bool = False,
    no_fetch: bool = False,
    allow_branch_name: bool = False,
) -> None:
    r = resolve_repo(alias)
    require_writable(r, allow_reference)
    repo_path = Path(r["path"])
    if not repo_path.exists():
        print(
            f"{RED}Repo missing at {repo_path}.{RESET}\n"
            f"Check {manifest_path} or clone from {r.get('remote', '<remote>')}.",
            file=sys.stderr,
        )
        sys.exit(1)

    if branch.startswith("-") or run_git(repo_path, ["check-ref-format", "refs/heads/" + branch], True).returncode:
        sys.exit("无效分支名，已中止。")
    default_branch = r["defaultBranch"]
    target_branch = closed_loop_target_branch(r)
    base_branch = target_branch or default_branch
    local_ref = f"refs/heads/{branch}"
    remote_ref = f"refs/remotes/origin/{branch}"
    local_exists = run_git(repo_path, ["show-ref", "--verify", "--quiet", local_ref]).returncode == 0
    if not no_fetch:
        # 先区分远端新分支、已删除的缓存引用和查询失败，只更新本次需要的引用。
        lookup = run_git(repo_path, ["ls-remote", "--exit-code", "--heads", "origin", local_ref], True, remote=True)
        if lookup.returncode not in (0, 2):
            sys.exit(f"无法查询 origin/{branch}，未创建工作树。明确使用离线基线时加 --no-fetch。")
        remote_exists = lookup.returncode == 0
        branches = [default_branch]
        if base_branch not in branches:
            branches.append(base_branch)
        if remote_exists and branch not in branches:
            branches.append(branch)
        refspecs = [f"+refs/heads/{name}:refs/remotes/origin/{name}" for name in branches]
        fetch_res = run_git(repo_path, ["fetch", "--atomic", "origin", *refspecs], capture=True, remote=True)
        if fetch_res.returncode != 0:
            sys.exit(f"无法更新远端分支 {', '.join(branches)}，未创建工作树。明确使用离线基线时加 --no-fetch。")
        if local_exists and remote_exists:
            included = run_git(repo_path, ["merge-base", "--is-ancestor", remote_ref, local_ref])
            if included.returncode:
                sys.exit(f"无法确认本地 {branch} 包含最新远端提交。请先检查分支差异，已保留本地提交。")
    else:
        print(f"{YELLOW}离线模式：仅使用本地已有引用，未核实远端版本。{RESET}")
        remote_exists = run_git(repo_path, ["show-ref", "--verify", "--quiet", remote_ref]).returncode == 0

    if not local_exists and not remote_exists and not allow_branch_name:
        validate_new_branch(branch, r)

    if WT_BASE is None:
        sys.exit(f"{manifest_path} 缺少 worktreeBaseDir 配置，无法创建工作树。")
    target_dir = WT_BASE / r["name"] / sanitize_branch(branch)
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    if local_exists:
        cmd = ["worktree", "add", str(target_dir), branch]
    elif remote_exists:
        cmd = ["worktree", "add", "-b", branch, str(target_dir), remote_ref]
    else:
        base = base_ref or f"refs/remotes/origin/{base_branch}"
        def valid_commit(ref: str) -> bool:
            return run_git(repo_path, ["rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}"], True).returncode == 0
        if no_fetch and not base_ref and not valid_commit(base):
            base = f"refs/heads/{base_branch}"
        if base.startswith("-") or not valid_commit(base):
            sys.exit(f"找不到有效的基线 {base}，未创建工作树。")
        cmd = ["worktree", "add", "-b", branch, str(target_dir), base]

    print(f"{CYAN}Running:{RESET} git -C {repo_path} {' '.join(cmd)}")
    res = run_git(repo_path, cmd)
    if res.returncode != 0:
        sys.exit(res.returncode)
    print(f"{GREEN}Worktree ready:{RESET} {target_dir}")


def cmd_remove(alias: str, target: str, force: bool, allow_reference: bool) -> None:
    r = resolve_repo(alias)
    require_writable(r, allow_reference)
    repo_path = Path(r["path"])
    # 以 Git 记录为准，避免 debug/foo 与 debug-foo 映射到同一目录时误删。
    result = run_git(repo_path, ["worktree", "list", "--porcelain", "-z"], True)
    if result.returncode:
        sys.exit("无法读取工作树清单。")
    paths = []
    for record in result.stdout.split("\0\0"):
        fields = record.split("\0")
        if not fields[0].startswith("worktree "):
            continue
        path = Path(fields[0][9:])
        if f"branch refs/heads/{target}" in fields or path.resolve() == Path(target).resolve():
            paths.append(path)
    if len(paths) != 1 or paths[0].resolve() == repo_path.resolve():
        sys.exit("找不到唯一的独立工作树，请提供完整分支名或绝对路径。")
    # Git 默认会删除被忽略的文件。只豁免仓库根下可重建的缓存目录。
    tree = paths[0]
    os.environ["LC_ALL"] = "C"  # 固定 Git 诊断格式，仅影响本次清理
    status = run_git(tree, ["status", "--porcelain=v1", "-z", "--no-renames",
                            "-uall", "--ignored=matching", "--ignore-submodules=none"], True)
    if status.stderr:
        print(status.stderr, end="", file=sys.stderr)
    # 用户级 attributes 文件不决定忽略范围。任何其他警告都可能意味着漏扫。
    def global_attributes_warning(line):
        match = re.fullmatch(r"warning: unable to access '(/[^']*/(?:\.attributes_global|\.config/git/attributes))': .+", line)
        return match and not Path(match[1]).is_relative_to(tree)

    if status.returncode or not all(map(global_attributes_warning, status.stderr.splitlines())):
        sys.exit("不能完整检查工作树状态，已保留。")
    finder_files = False
    caches = {
        "target/", ".next/", "node_modules/", "__pycache__/", ".pytest_cache/",
        "dist/", "build/", ".vite/", ".turbo/", ".cache/", "coverage/",
        ".vitest/", ".mypy_cache/", ".ruff_cache/", "htmlcov/",
    }
    nested_caches = {
        "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        ".vite", ".turbo", ".cache", "dist", "coverage",
    }
    generated_files = {"next-env.d.ts", "tsconfig.tsbuildinfo", ".eslintcache", ".coverage"}
    main_node_modules = repo_path.resolve() / "node_modules"
    def _no_symlink_in_tree(target_path: Path) -> bool:
        cur = target_path
        while cur != tree and cur.is_relative_to(tree):
            if cur.is_symlink():
                return False
            cur = cur.parent
        return True
    for entry in status.stdout.split("\0"):
        if not entry:
            continue
        path = entry[3:]
        file = tree / path
        if entry[:3] in ("!! ", "?? ") and file.name == ".DS_Store":
            if not file.is_file() or file.is_symlink():
                sys.exit(f"非普通 Finder 文件 {path!r}，已保留。")
            finder_files |= entry.startswith("?? ")
            continue
        if entry.startswith("!! "):
            if (path in generated_files or ("/" not in path and path.endswith(".tsbuildinfo"))) and file.is_file() and not file.is_symlink():
                continue
            if (path in ("node_modules", "node_modules/")
                    and file.is_symlink() and file.resolve() == main_node_modules):
                continue
            if (path in caches or Path(path).name in nested_caches) and file.is_dir() and _no_symlink_in_tree(file):
                continue
        if entry.startswith("!! ") or not force:
            sys.exit(f"工作树包含需保留的文件 {path!r}。请先确认并迁走或处理后重试。")
    cmd = ["worktree", "remove"]
    if force:
        cmd.append("--force")
    cmd.extend(["--", str(paths[0])])
    print(f"{CYAN}Running:{RESET} git -C {repo_path} {' '.join(cmd)}")
    if finder_files and not force:
        # 让 Git 复核干净状态，不为 Finder 文件启用强制删除或修改仓库配置。
        with tempfile.NamedTemporaryFile("w") as ignore:
            ignore.write(".DS_Store\n!.DS_Store/\n")
            ignore.flush()
            sys.exit(run_git(repo_path, ["-c", f"core.excludesFile={ignore.name}", *cmd]).returncode)
    sys.exit(run_git(repo_path, cmd).returncode)


def cmd_prune(alias: str | None, include_all: bool, allow_reference: bool) -> None:
    if not repos:
        if alias:
            resolve_repo(alias)
        if no_repo_work:
            print(f"{YELLOW}当前 Work（{current_work}）未配置 Git 仓库，无需清理 worktree。{RESET}")
            return
        print(f"{RED}No repositories configured in {manifest_path}. Follow the setup checklist in README.md.{RESET}", file=sys.stderr)
        sys.exit(1)
    targets = [resolve_repo(alias)] if alias else default_targets(include_all)
    # 批量操作先检查全部权限，避免只执行了一半才发现无权操作。
    for repo in targets:
        require_writable(repo, allow_reference)
    for repo in targets:
        path = Path(repo["path"])
        if path.exists():
            print(f"{BOLD}{CYAN}[{repo['alias']}]{RESET} Pruning stale worktrees...")
            result = run_git(path, ["worktree", "prune", "-v"])
            if result.returncode:
                sys.exit(result.returncode)


parser = argparse.ArgumentParser(prog="./scripts/worktree.sh", allow_abbrev=False)
actions = parser.add_subparsers(dest="action")
for name in ("list", "add", "remove", "prune"):
    command = actions.add_parser(name, allow_abbrev=False)
    if name in ("list", "prune"):
        group = command.add_mutually_exclusive_group()
        group.add_argument("alias", nargs="?")
        group.add_argument("--all", action="store_true")
    else:
        command.add_argument("alias")
    if name != "list":
        command.add_argument("--allow-reference", action="store_true", help="已明确获准修改参考仓")
    if name == "add":
        command.add_argument("branch")
        command.add_argument("base_ref", nargs="?")
        command.add_argument("--no-fetch", action="store_true")
        command.add_argument("--allow-branch-name", action="store_true")
    if name == "remove":
        command.add_argument("target", help="分支名或工作树路径")
        command.add_argument("--force", "-f", action="store_true")

args = parser.parse_args(["--help"] if sys.argv[3:] == ["help"] else sys.argv[3:])
if args.action == "list":
    cmd_list(args.alias, args.all)
elif args.action == "add":
    cmd_add(args.alias, args.branch, args.base_ref, args.allow_reference, args.no_fetch, args.allow_branch_name)
elif args.action == "remove":
    cmd_remove(args.alias, args.target, args.force, args.allow_reference)
elif args.action == "prune":
    cmd_prune(args.alias, args.all, args.allow_reference)
else:
    parser.print_help()
PY
