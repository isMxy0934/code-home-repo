#!/usr/bin/env python3
"""本地测试凭据与受检推送。只接受清洁工作树，推送使用已验证的精确 SHA。"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from project import ROOT, load_manifest, remote_id, repository, work_name


def git(tree, *args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", tree, *args], text=True).strip()


def _valid_ref(ref):
    return isinstance(ref, str) and bool(ref) and not ref.startswith("-")


def is_ancestor(tree, ancestor, descendant):
    """Return whether ancestor commit is reachable from descendant commit."""
    if not (_valid_ref(ancestor) and _valid_ref(descendant)):
        return False
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
    ).returncode == 0


def merge_base(tree, first, second):
    """Return the common merge-base commit SHA of two refs, or None if unavailable."""
    if not (_valid_ref(first) and _valid_ref(second)):
        return None
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "merge-base", first, second],
        capture_output=True, text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def base_compatible(tree, recorded_base, current_base, sha):
    """Check whether a gate receipt's recorded base remains valid against current_base."""
    if not is_ancestor(tree, recorded_base, current_base):
        return False
    if recorded_base == current_base or is_ancestor(tree, sha, current_base):
        return True
    cur_mb = merge_base(tree, current_base, sha)
    rec_mb = merge_base(tree, recorded_base, sha)
    return bool(cur_mb and cur_mb == rec_mb)


def snapshot(repo, tree, runner):
    if Path(git(tree, "rev-parse", "--show-toplevel")).resolve() != tree:
        raise ValueError("请指定工作树根目录")
    def common(path):
        return (Path(path) / git(path, "rev-parse", "--git-common-dir")).resolve()
    if common(tree) != common(repo["path"]):
        raise ValueError("工作树与清单中的仓库不匹配")
    urls = git(tree, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or remote_id(urls[0]) != remote_id(repo["remote"]):
        raise ValueError("origin 推送目标与清单不一致")
    if git(tree, "status", "--porcelain=v1", "-uall", "--ignore-submodules=none"):
        raise ValueError("工作树不干净，请先提交改动。调试可单独运行 test.sh")
    ref = git(tree, "symbolic-ref", "HEAD")
    if not ref.startswith("refs/heads/"):
        raise ValueError("请使用本地分支")
    digest = hashlib.sha256(runner.read_bytes())
    counter = runner.parents[2] / "test_counts.py"
    if counter.is_file():
        digest.update(counter.read_bytes())
    return dict(repo=repo["name"], tree=str(tree), branch=ref.removeprefix("refs/heads/"),
                sha=git(tree, "rev-parse", "HEAD"), runner=digest.hexdigest())


def valid_counts(counts, phases):
    return (isinstance(counts, dict) and set(counts) == set(phases)
            and all(type(n) is int and n > 0 for n in counts.values()))


def branch_policy(repo):
    if "branchPolicy" in repo:
        return repo["branchPolicy"] or {}
    return load_manifest().get("branchPolicy") or {}


def validate_push_target(current_branch, target, policy):
    if target is None:
        return current_branch
    if not target or target.startswith("-") or "\0" in target:
        raise ValueError("无效目标分支名")
    if subprocess.run(["git", "check-ref-format", "refs/heads/" + target], capture_output=True).returncode:
        raise ValueError(f"无效目标分支名：{target}")
    if target == current_branch:
        return target
    prefix = policy.get("quickDeployPrefix") or ""
    if not prefix or not target.startswith(prefix):
        raise ValueError(f"跨分支推送仅允许 {prefix or '<未配置>'} 前缀，当前目标：{target}")
    body = target[len(prefix):]
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", body):
        raise ValueError(f"目标分支 {target} 不符合 {prefix}<kebab-case> 命名规范")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "check", "push"):
        cmd = sub.add_parser(name, allow_abbrev=False)
        cmd.add_argument("repo")
        cmd.add_argument("tree", type=Path)
        if name == "run":
            cmd.add_argument("options", nargs=argparse.REMAINDER)
        elif name == "push":
            cmd.add_argument("--target", help="可选目标分支（跨分支仅限 quickDeployPrefix/<kebab-case>）")
    args = parser.parse_args()
    options = getattr(args, "options", [])
    if args.action == "run" and any(o == "--target" or o.startswith("--target=") for o in options):
        parser.error("只有 push 接受 --target")
    repo = repository(args.repo)
    phases = repo.get("testPhases")
    if not isinstance(phases, list) or not phases:
        parser.error("主力仓未配置 testPhases")
    tree = args.tree.resolve()
    runner = ROOT / "work" / work_name() / "env" / repo["name"] / "local/test.sh"
    folder = ROOT / ".local/test-gates" / work_name()
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(tree)).hexdigest()
    record = folder / (key + ".json")
    with (folder / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "run":
            record.unlink(missing_ok=True)
        state = snapshot(repo, tree, runner)
        task = os.getenv("WF_GATE_TASK")
        if task:
            base = git(tree, "rev-parse", "refs/remotes/origin/" + repo["defaultBranch"])
            if state["branch"] != os.getenv("WF_GATE_BRANCH", state["branch"]):
                raise ValueError("测试期间代码版本或工作树分支发生变化")
            if args.action == "run" and (base != os.getenv("WF_GATE_BASE") or state["sha"] != os.getenv("WF_GATE_SHA")):
                raise ValueError("测试期间代码版本或远端基线发生变化")
        if args.action == "run":
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                results = Path(temp) / "counts"
                env = dict(os.environ, HOME_TEST_TREE=str(tree), HOME_TEST_RESULTS=str(results),
                           HOME_TEST_BASE="refs/remotes/origin/" + repo["defaultBranch"])
                subprocess.run([runner, *options], cwd=tree, env=env, check=True)
                if not results.is_file():
                    raise ValueError("测试脚本没有上报实际用例数")
                counts = {}
                for line in results.read_text().splitlines():
                    data = json.loads(line)
                    if not isinstance(data, dict) or counts.keys() & data.keys():
                        raise ValueError("测试阶段重复或无效")
                    counts.update(data)
                if not valid_counts(counts, phases):
                    raise ValueError(f"测试阶段不完整或无成功用例，要求 {phases}")
                if snapshot(repo, tree, runner) != state:
                    raise ValueError("测试期间代码版本或测试脚本发生变化")
                proof = dict(state=state, options=options, passed=counts,
                             time=datetime.now(timezone.utc).isoformat())
                if task:
                    if git(tree, "rev-parse", env["HOME_TEST_BASE"]) != base:
                        raise ValueError("测试期间代码版本或远端基线发生变化")
                    proof.update(task=task, base=base)
                results.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
                results.replace(record)
        else:
            proof = json.loads(record.read_text()) if record.is_file() else {}
            if (not isinstance(proof, dict) or proof.get("state") != state
                    or task and (proof.get("task") != task
                                 or not base_compatible(tree, proof.get("base"), base, state["sha"])
                                 or proof.get("time") != os.getenv("WF_GATE_TIME"))
                    or not valid_counts(proof.get("passed"), phases)):
                raise ValueError("当前工作树、分支或提交缺少有效测试结果，请重新运行 wf gate run")
        target_branch = None
        if args.action == "push":
            target_branch = validate_push_target(state["branch"], args.target, branch_policy(repo))
        summary = os.environ.get("WF_SUMMARY") == "1"
        if not summary:
            print(f"通过 {state['repo']} {state['branch']} @ {state['sha']} "
                  f"{proof['passed']} {proof['options']} {proof['time']}", flush=True)
        if args.action == "push":
            if target_branch != state["branch"] and not summary:
                print(f"推送目标：{target_branch}", flush=True)
            subprocess.run(["git", "-C", tree, "push", "--no-follow-tags", "origin",
                            state["sha"] + ":refs/heads/" + target_branch], check=True)
        if summary:
            print("\n" + json.dumps(dict(sha=state["sha"], passed=proof["passed"], time=proof["time"])), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"门禁未放行：{exc}")
