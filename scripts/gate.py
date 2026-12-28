#!/usr/bin/env python3
"""本地测试凭据与受检推送。只接受清洁工作树，推送使用已验证的精确 SHA。"""
import argparse
import fcntl
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from project import (
    ROOT, filter_work_repos, git_repos, load_manifest, load_work_meta,
    remote_id, repository, work_name,
)


def _local_git_env():
    return dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def _remote_git_env():
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if env.get("GIT_CONFIG_GLOBAL") == "/dev/null":
        env.pop("GIT_CONFIG_GLOBAL", None)
    if env.get("GIT_CONFIG_NOSYSTEM") == "1":
        env.pop("GIT_CONFIG_NOSYSTEM", None)
    return env


def git(tree, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", tree, *args],
        text=True, env=_local_git_env(),
    ).strip()


def _valid_ref(ref):
    return isinstance(ref, str) and bool(ref) and not ref.startswith("-")


def is_ancestor(tree, ancestor, descendant):
    """Return whether ancestor commit is reachable from descendant commit."""
    if not (_valid_ref(ancestor) and _valid_ref(descendant)):
        return False
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True, env=_local_git_env(),
    ).returncode == 0


def merge_base(tree, first, second):
    """Return the common merge-base commit SHA of two refs, or None if unavailable."""
    if not (_valid_ref(first) and _valid_ref(second)):
        return None
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "merge-base", first, second],
        capture_output=True, text=True, env=_local_git_env(),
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


def runner_digest(runner):
    digest = hashlib.sha256(runner.read_bytes())
    counter = runner.parents[2] / "test_counts.py"
    if counter.is_file():
        digest.update(counter.read_bytes())
    return digest.hexdigest()


_SENSITIVE_NAME_RE = re.compile(r"(?i)\.env|password|token|secret|credential|\.pem|\.key|[a-zA-Z0-9]{32}")


def _dirty_preview(tree, limit=5):
    raw = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", tree, "status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"],
        env=_local_git_env(),
    )
    if not raw:
        return [], 0
    tokens = raw.split(b"\0")
    files = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        text = os.fsdecode(entry)
        xy = text[:2]
        path = text[3:] if len(text) > 3 else text.strip()
        if ("R" in xy or "C" in xy) and idx < len(tokens):
            idx += 1
        if path:
            files.append("<redacted>" if _SENSITIVE_NAME_RE.search(path) else path)
    return files[:limit], len(files)


def snapshot(repo, tree, runner, *, collect_all=False):
    issues = []
    info = git(tree, "rev-parse", "--show-toplevel", "--git-common-dir", "HEAD", "--symbolic-full-name", "HEAD").splitlines()
    if len(info) != 4:
        raise ValueError("无法读取工作树 Git 信息")
    toplevel, tree_common_raw, head_sha, ref = info
    if Path(toplevel).resolve() != tree:
        if not collect_all:
            raise ValueError("请指定工作树根目录")
        issues.append("请指定工作树根目录")
    tree_common = (tree / tree_common_raw).resolve()
    repo_path = Path(repo["path"]).resolve()
    if repo_path != tree:
        repo_common = (repo_path / git(repo_path, "rev-parse", "--git-common-dir")).resolve()
        if tree_common != repo_common:
            if not collect_all:
                raise ValueError("工作树与清单中的仓库不匹配")
            issues.append("工作树与清单中的仓库不匹配")
    urls = git(tree, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or remote_id(urls[0]) != remote_id(repo["remote"]):
        if not collect_all:
            raise ValueError("origin 推送目标与清单不一致")
        issues.append("origin 推送目标与清单不一致")
    preview, total = _dirty_preview(tree)
    if total:
        suffix = f"（{total} 项：{', '.join(preview)}{' 等' if total > len(preview) else ''}）" if preview else ""
        msg = f"工作树不干净{suffix}，请先提交改动。调试可单独运行 test.sh"
        if not collect_all:
            raise ValueError(msg)
        issues.append(msg)
    if not ref.startswith("refs/heads/"):
        if not collect_all:
            raise ValueError("请使用本地分支")
        issues.append("请使用本地分支")
    if not runner.is_file():
        msg = f"缺少本地测试脚本：{runner.name}"
        if not collect_all:
            raise ValueError(msg)
        issues.append(msg)
    if issues:
        if len(issues) == 1:
            raise ValueError(issues[0])
        raise ValueError(f"门禁前置预检未通过（共 {len(issues)} 项）：" + "；".join(issues))
    return dict(repo=repo["name"], tree=str(tree), branch=ref.removeprefix("refs/heads/"),
                sha=head_sha, runner=runner_digest(runner))


def _light_phases(repo):
    full = repo.get("testPhases")
    light = repo.get("lightTestPhases")
    if (isinstance(full, list) and isinstance(light, list) and light
            and all(isinstance(p, str) and p for p in light)
            and len(light) == len(set(light)) and set(light) <= set(full)):
        return light
    return None


def _effective_base_ref(repo, wname=None, *, root=None):
    base_root = ROOT if root is None else Path(root)
    default_ref = "refs/remotes/origin/" + repo["defaultBranch"]
    if not wname:
        return default_ref, None
    wf_path = base_root / "work" / wname / "config" / "workflow.json"
    if not wf_path.exists() and not wf_path.is_symlink():
        return default_ref, None
    from workflow import core as wf_core, packs as wf_packs
    try:
        work_meta = load_work_meta(wname, root=base_root)
        return wf_packs.effective_base_ref({**work_meta, "name": wname}, repo, root=base_root)
    except wf_core.Error as exc:
        raise ValueError(str(exc)) from None


def _resolve_base_sha(tree, base_ref, target_branch=None):
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "rev-parse", "--verify", "--quiet", base_ref + "^{commit}"],
        capture_output=True, text=True, env=_local_git_env(),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        if target_branch:
            raise ValueError(f"远端跟踪分支 origin/{target_branch} 不存在，无法确定自治基线，请先创建并 fetch 该目标分支")
        raise ValueError(f"无法解析远端基线 {base_ref}")
    return proc.stdout.strip()


def _verify_locked(repo, tree, runner, record, phases, *, task=None, expected_time=None, expected_branch=None, expected_level=None, wname=None, root=None):
    """在已持 LOCK_SH 锁的前提下核验本地门禁收据。"""
    if repo.get("mode") != "active":
        raise ValueError("仅主力仓（active）支持门禁校验")
    state = snapshot(repo, tree, runner)
    base = None
    if task:
        base_ref, target_branch = _effective_base_ref(repo, wname, root=root)
        base = _resolve_base_sha(tree, base_ref, target_branch)
        if expected_branch is not None and state["branch"] != expected_branch:
            raise ValueError("测试期间代码版本或工作树分支发生变化")
    proof = json.loads(record.read_text()) if record.is_file() else {}
    req_phases = phases
    if isinstance(proof, dict) and proof.get("tier") == "light":
        light = _light_phases(repo)
        if expected_level != "light" or not light:
            raise ValueError("当前任务为 standard 级或未启用轻量门禁，需重新运行完整 wf gate run")
        req_phases = light
    if (not isinstance(proof, dict) or proof.get("state") != state
            or task and (proof.get("task") != task
                         or not base_compatible(tree, proof.get("base"), base, state["sha"])
                         or proof.get("time") != expected_time)
            or not valid_counts(proof.get("passed"), req_phases)):
        raise ValueError("当前工作树、分支或提交缺少有效测试结果，请重新运行 wf gate run")
    return state, proof


def check_receipt(repo, tree, runner, folder, *, task=None, expected_time=None, expected_branch=None, expected_level=None):
    """只读核验本地门禁收据（持 LOCK_SH 共享锁），供 gate check 与 delivery.live_checks 复用。"""
    if repo.get("mode") != "active":
        raise ValueError("仅主力仓（active）支持门禁校验")
    phases = repo.get("testPhases")
    if not isinstance(phases, list) or not phases:
        raise ValueError("主力仓未配置 testPhases")
    tree = Path(tree).resolve()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(tree)).hexdigest()
    record = folder / (key + ".json")
    with (folder / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return _verify_locked(
            repo, tree, runner, record, phases,
            task=task, expected_time=expected_time, expected_branch=expected_branch, expected_level=expected_level,
            wname=folder.name, root=folder.parents[2],
        )


def valid_counts(counts, phases):
    return (isinstance(counts, dict) and set(counts) == set(phases)
            and all(type(n) is int and n > 0 for n in counts.values()))


def branch_policy(repo):
    if "branchPolicy" in repo:
        return repo["branchPolicy"] or {}
    return load_manifest().get("branchPolicy") or {}


def validate_push_target(current_branch, target, policy, default_branch=None):
    resolved = current_branch if target is None else target
    if default_branch and resolved == default_branch:
        raise ValueError(f"禁止通过 gate push 推送至默认分支：{default_branch}")
    if target is None:
        return current_branch
    if not target or target.startswith("-") or "\0" in target:
        raise ValueError("无效目标分支名")
    if subprocess.run(
        ["git", "check-ref-format", "refs/heads/" + target],
        capture_output=True, env=_local_git_env(),
    ).returncode:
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


def _match_path_glob(path, pattern):
    if fnmatchcase(path, pattern) or fnmatchcase("/" + path, pattern):
        return True
    if "/**/" in pattern:
        collapsed = pattern.replace("/**/", "/")
        if fnmatchcase(path, collapsed) or fnmatchcase("/" + path, collapsed):
            return True
    if pattern.startswith("**/"):
        tail = pattern[3:]
        if fnmatchcase(path, tail) or fnmatchcase("/" + path, tail):
            return True
    return False


def _resolve_remote_head(repo, tree, target_branch):
    if remote_id(git(tree, "remote", "get-url", "origin")) != remote_id(repo["remote"]):
        raise ValueError("origin 拉取目标与清单不一致")
    expected_ref = "refs/heads/" + target_branch
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "ls-remote", "--heads", "origin", expected_ref],
        capture_output=True, text=True, env=_remote_git_env(),
    )
    if proc.returncode != 0:
        raise ValueError(f"无法查询 origin/{target_branch}，请检查远端连接")
    matches = [
        parts[0].strip()
        for line in proc.stdout.splitlines()
        if len(parts := line.split("\t", 1)) == 2 and parts[1] == expected_ref
    ]
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", matches[0]):
        raise ValueError(f"远端跟踪分支 origin/{target_branch} 不存在，无法执行 gate land")
    return matches[0]


def _diff_paths_with_renames(tree, base_sha, sha):
    raw = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", tree, "diff", "--name-status", "-M", "-z",
         f"{base_sha}...{sha}", "--"],
        env=_local_git_env(),
    )
    tokens = raw.split(b"\0")
    paths = []
    idx = 0
    while idx < len(tokens) and tokens[idx]:
        status = tokens[idx].decode("utf-8", "surrogateescape")
        idx += 1
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                raise ValueError("git diff 输出格式异常")
            paths.append(os.fsdecode(tokens[idx]))
            paths.append(os.fsdecode(tokens[idx + 1]))
            idx += 2
        else:
            if idx >= len(tokens):
                raise ValueError("git diff 输出格式异常")
            paths.append(os.fsdecode(tokens[idx]))
            idx += 1
    return list(dict.fromkeys(paths))


def _prepare_land_target(repo, tree, sha, wname, task):
    from workflow import core as wf_core, packs as wf_packs
    if not task:
        raise ValueError("gate land 必须通过已验证的活跃 delivery 任务执行")
    work_meta = load_work_meta(wname, root=ROOT)
    work_repos = filter_work_repos(git_repos(load_manifest(wname, ROOT)), work_meta)
    work_ctx = {
        **work_meta,
        "name": wname,
        "repos": work_meta.get("repos") or [r["alias"] for r in work_repos] or [repo["alias"]],
    }
    try:
        wf = wf_packs.resolve_workflow(work_ctx, root=ROOT)
        if wf.autonomy.mode != "closed-loop":
            raise ValueError("仅 autonomy.mode=closed-loop 的 Work 允许执行 gate land")
        wf_packs.validate_autonomy_repos(wf, work_repos)
    except wf_core.Error as exc:
        raise ValueError(str(exc)) from None
    target_branch = wf.autonomy.target_branch
    if not target_branch or target_branch == repo["defaultBranch"]:
        raise ValueError(f"autonomy.target_branch 无效或等于默认分支：{repo['defaultBranch']}")
    expected_target = os.getenv("WF_GATE_TARGET_BRANCH")
    if expected_target and expected_target != target_branch:
        raise ValueError("执行期间 autonomy.target_branch 发生变化")
    remote_sha = _resolve_remote_head(repo, tree, target_branch)
    if subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "cat-file", "-e", f"{remote_sha}^{{commit}}"],
        capture_output=True, env=_local_git_env(),
    ).returncode != 0:
        raise ValueError(f"远端目标分支 origin/{target_branch} 包含本地未知提交（non-fast-forward），请先同步远端基线")
    if not is_ancestor(tree, remote_sha, sha):
        raise ValueError(f"远端目标分支 origin/{target_branch} 已前移或分叉（non-fast-forward），当前 HEAD 非远端最新提交后代")
    changed_paths = _diff_paths_with_renames(tree, remote_sha, sha)
    protected_hits = [p for p in changed_paths if any(_match_path_glob(p, pat) for pat in wf.autonomy.protected_paths)]
    if protected_hits:
        raise ValueError(f"变更命中受保护路径（autonomy.protected_paths），禁止 gate land：{', '.join(protected_hits[:8])}")
    expected_base = os.getenv("WF_GATE_BASE")
    if expected_base and remote_sha != expected_base:
        raise ValueError(f"远端目标分支 origin/{target_branch} 已相对门禁基线变化（non-fast-forward），请同步基线并重跑门禁与盲审")
    return target_branch, remote_sha


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "check", "push", "land"):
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
    wname = work_name()
    runner = ROOT / "work" / wname / "env" / repo["name"] / "local/test.sh"
    folder = ROOT / ".local/test-gates" / wname
    task = os.getenv("WF_GATE_TASK")
    gate_level = os.getenv("WF_GATE_LEVEL")
    summary = os.environ.get("WF_SUMMARY") == "1"
    if args.action == "check":
        state, proof = check_receipt(
            repo, tree, runner, folder,
            task=task, expected_time=os.getenv("WF_GATE_TIME"), expected_branch=os.getenv("WF_GATE_BRANCH"),
            expected_level=gate_level,
        )
        if not summary:
            print(f"通过 {state['repo']} {state['branch']} @ {state['sha']} "
                  f"{proof['passed']} {proof['options']} {proof['time']}", flush=True)
        else:
            print("\n" + json.dumps(dict(sha=state["sha"], passed=proof["passed"], time=proof["time"])), flush=True)
        return
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(tree)).hexdigest()
    record = folder / (key + ".json")
    with (folder / (key + ".lock")).open("a") as lock:
        lock_mode = fcntl.LOCK_EX if args.action == "run" else fcntl.LOCK_SH
        fcntl.flock(lock, lock_mode | fcntl.LOCK_NB)
        if args.action == "run":
            req_phases = phases
            tier = None
            if "--unit-only" in options:
                if gate_level != "light":
                    raise ValueError("仅 light 级任务允许使用 --unit-only 轻量门禁，standard 任务须运行完整门禁")
                light = _light_phases(repo)
                if not light:
                    raise ValueError("当前仓库未配置 lightTestPhases，不能使用 --unit-only 门禁")
                req_phases = light
                tier = "light"
            record.unlink(missing_ok=True)
            state = snapshot(repo, tree, runner, collect_all=True)
            base_ref, target_branch = _effective_base_ref(repo, wname)
            if task:
                base = _resolve_base_sha(tree, base_ref, target_branch)
                if state["branch"] != os.getenv("WF_GATE_BRANCH", state["branch"]):
                    raise ValueError("测试期间代码版本或工作树分支发生变化")
                if base != os.getenv("WF_GATE_BASE") or state["sha"] != os.getenv("WF_GATE_SHA"):
                    raise ValueError("测试期间代码版本或远端基线发生变化")
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                results = Path(temp) / "counts"
                env = dict(os.environ, HOME_TEST_TREE=str(tree), HOME_TEST_RESULTS=str(results),
                           HOME_TEST_BASE=base_ref)
                subprocess.run([runner, *options], cwd=tree, env=env, check=True)
                if not results.is_file():
                    raise ValueError("测试脚本没有上报实际用例数")
                counts = {}
                for line in results.read_text().splitlines():
                    data = json.loads(line)
                    if not isinstance(data, dict) or counts.keys() & data.keys():
                        raise ValueError("测试阶段重复或无效")
                    counts.update(data)
                if not valid_counts(counts, req_phases):
                    raise ValueError(f"测试阶段不完整或无成功用例，要求 {req_phases}")
                if snapshot(repo, tree, runner) != state:
                    raise ValueError("测试期间代码版本或测试脚本发生变化")
                proof = dict(state=state, options=options, passed=counts,
                             time=datetime.now(timezone.utc).isoformat())
                if tier:
                    proof["tier"] = tier
                if task:
                    if git(tree, "rev-parse", env["HOME_TEST_BASE"]) != base:
                        raise ValueError("测试期间代码版本或远端基线发生变化")
                    proof.update(task=task, base=base)
                results.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
                results.replace(record)
        else:
            if args.action == "push":
                cur_ref = git(tree, "symbolic-ref", "--short", "HEAD")
                validate_push_target(cur_ref, args.target, branch_policy(repo), default_branch=repo["defaultBranch"])
            state, proof = _verify_locked(
                repo, tree, runner, record, phases,
                task=task, expected_time=os.getenv("WF_GATE_TIME"), expected_branch=os.getenv("WF_GATE_BRANCH"),
                expected_level=gate_level, wname=wname,
            )
        target_branch = None
        remote_sha = None
        if args.action == "push":
            target_branch = validate_push_target(
                state["branch"], args.target, branch_policy(repo), default_branch=repo["defaultBranch"],
            )
        elif args.action == "land":
            expected_sha = os.getenv("WF_GATE_SHA")
            if expected_sha and state["sha"] != expected_sha:
                raise ValueError("门禁提交 SHA 与当前 HEAD 不一致，请重跑门禁")
            target_branch, remote_sha = _prepare_land_target(repo, tree, state["sha"], wname, task)
        if not summary:
            print(f"通过 {state['repo']} {state['branch']} @ {state['sha']} "
                  f"{proof['passed']} {proof['options']} {proof['time']}", flush=True)
        if args.action in ("push", "land"):
            if target_branch != state["branch"] and not summary:
                print(f"推送目标：{target_branch}", flush=True)
            push_cmd = ["git", "-C", tree, "push", "--no-follow-tags"]
            if args.action == "land":
                push_cmd.append(f"--force-with-lease=refs/heads/{target_branch}:{remote_sha}")
            push_cmd.extend(["origin", state["sha"] + ":refs/heads/" + target_branch])
            subprocess.run(push_cmd, env=_remote_git_env(), check=True)
            if args.action == "land":
                subprocess.run(
                    ["git", "--no-optional-locks", "-C", tree, "update-ref",
                     f"refs/remotes/origin/{target_branch}", state["sha"]],
                    capture_output=True, env=_local_git_env(),
                )
        if summary:
            print("\n" + json.dumps(dict(sha=state["sha"], passed=proof["passed"], time=proof["time"])), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"门禁未放行：{exc}")
