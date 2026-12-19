#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 引用错误也应展示当前工作树，最后向调用方保留自检退出码。
doctor_rc=0
python3 -B "$SCRIPT_DIR/doctor.py" || doctor_rc=$?

python3 -B - "$SCRIPT_DIR" "$REPO_ROOT" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
DIM = "\033[2m"

script_dir = Path(sys.argv[1])
home_root = Path(sys.argv[2])
sys.path.insert(0, str(script_dir))
from project import manifest_path as resolve_manifest_path, work_name

current_work = work_name(home_root)
manifest_path = resolve_manifest_path(current_work, home_root)
if not manifest_path.exists():
    print(f"{RED}Missing {manifest_path}. Follow the setup checklist in README.md to configure repos.{RESET}", file=sys.stderr)
    sys.exit(1)

manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
repos = manifest.get("repos") or []
if not repos:
    print(f"{RED}No repositories configured in {manifest_path}. Follow the setup checklist in README.md.{RESET}", file=sys.stderr)
    sys.exit(1)


def git(repo: Path, *args: str) -> tuple[int, str]:
    res = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    return res.returncode, res.stdout


def inspect_tree(path: Path) -> tuple[str, str, str]:
    rc, raw = git(path, "status", "--porcelain=v2", "--branch", "-z", "-uall")
    if rc:
        return "?", RED + "ERROR" + RESET, "无法读取 Git 状态"
    headers = {}
    modified = untracked = 0
    fields = iter(raw.split("\0"))
    for line in fields:
        if line.startswith("# "):
            key, _, value = line[2:].partition(" ")
            headers[key] = value
        elif line.startswith("? "):
            untracked += 1
        elif line:
            modified += 1
            if line.startswith("2 "):
                next(fields, None)  # rename 还有一个以 NUL 分隔的原始路径
    branch = headers.get("branch.head", "?")
    if branch == "(detached)":
        branch = "DETACHED " + headers.get("branch.oid", "")[:9]
    upstream = headers.get("branch.upstream")
    delta = headers.get("branch.ab", "不可用")
    tracking = f"{upstream} {delta}" if upstream else "无上游"
    if modified or untracked:
        return branch, YELLOW + f"dirty ({modified}M/{untracked}U)" + RESET, tracking
    return branch, GREEN + "clean" + RESET, tracking


print(f"{BOLD}{'ALIAS':<10}{'MODE':<11}{'REPOSITORY':<32}{'WT':<5}{'BRANCH':<32}{'STATE':<20}UPSTREAM (+ahead -behind){RESET}")
print("-" * 135)
missing_envs = []
for item in repos:
    if "WF_ALIASES" in os.environ and item["alias"] not in json.loads(os.environ["WF_ALIASES"]):
        continue
    name, mode = item["name"], item["mode"]
    path = Path(item["path"])
    prefix = f"{CYAN}{item['alias']:<10}{RESET}{mode:<11}{name:<32}"
    if not path.is_dir():
        print(f"{prefix}{RED}MISSING{RESET} {path}")
        continue
    if mode == "active" and not (home_root / "work" / current_work / "env" / name).exists():
        missing_envs.append(name)
    rc, raw = git(path, "worktree", "list", "--porcelain", "-z")
    if rc or not raw:
        print(f"{prefix}{RED}ERROR{RESET} 无法读取工作树")
        continue
    records = raw.rstrip("\0").split("\0\0")
    for i, record in enumerate(records):
        attrs = dict(field.partition(" ")[::2] for field in record.split("\0"))
        tree = Path(attrs["worktree"])
        label = attrs.get("branch", "DETACHED").removeprefix("refs/heads/")
        if "prunable" in attrs or not tree.is_dir():
            branch, state, upstream = label, YELLOW + "prunable / missing" + RESET, "-"
        else:
            branch, state, upstream = inspect_tree(tree)
        flags = " [locked]" if "locked" in attrs else ""
        lead = f"{prefix}{len(records):<5}" if not i else " " * 53 + "  ↳  "
        print(f"{lead}{branch:<31} {state:<29}{upstream}{flags}")
        if i or flags or "prunable" in attrs:
            print(f"{DIM}    {tree}{RESET}")

print(f"\n{DIM}上游差异基于本地跟踪引用，未联网更新。M 为变更项，U 为未跟踪文件。{RESET}")
if missing_envs:
    print(f"{YELLOW}缺少工作空间环境配置：{', '.join(missing_envs)}{RESET}")
PY
exit "$doctor_rc"
