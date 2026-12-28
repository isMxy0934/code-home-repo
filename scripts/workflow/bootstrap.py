"""上手引导命令：./wf init、./wf demo 与无 Work 时的框架级 ./wf doctor。"""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from . import packs
from .core import ROOT, Error, now, publish, require, safe, slug

IDENTIFIER = re.compile(r"[\w][\w.-]*")
DEFAULT_REPLAY = {
    "config": "synthetic-v1",
    "versions": {
        "base": {"scope_timeout": {"total": 1000, "errors": 30, "snapshot": "sample-v1", "coverage": True}},
        "first": {"scope_timeout": {"total": 1000, "errors": 20, "snapshot": "sample-v1", "coverage": True}},
        "second": {"scope_timeout": {"total": 1000, "errors": 5, "snapshot": "sample-v1", "coverage": True}},
        "short": {"scope_timeout": {"total": 3, "errors": 0, "snapshot": "sample-v1", "coverage": True}},
    },
}


def _git_readonly(path, *args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="/dev/null")
    try:
        p = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(path), *args],
            capture_output=True, text=True, env=env, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def _detect_stack(path):
    markers = (
        (("pom.xml", "build.gradle", "build.gradle.kts"), "Java"),
        (("pyproject.toml", "setup.py", "requirements.txt"), "Python"),
        (("go.mod",), "Go"),
        (("Cargo.toml",), "Rust"),
        (("tsconfig.json",), "TypeScript"),
        (("package.json",), "JavaScript"),
    )
    for files, stack in markers:
        if any((path / f).is_file() for f in files):
            return stack
    return "Unknown"


def _detect_context_files(path):
    found = []
    for name in ("AGENTS.md", "CLAUDE.md", "README.md"):
        candidate = path / name
        if candidate.is_file() and not candidate.is_symlink():
            found.append(name)
    return found


def _git_exec(path, *args, commit_identity=False):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="/dev/null")
    cmd = ["git", "--no-optional-locks", "-C", str(path)]
    if commit_identity:
        cmd.extend(["-c", "user.name=home-repo", "-c", "user.email=local@home-repo.invalid", "-c", "commit.gpgsign=false"])
    cmd.extend(args)
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=15)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or "").strip()
        raise Error("UNAVAILABLE", f"git {' '.join(args[:3])} 执行失败：{detail[:240] or '未知错误'}")
    return p.stdout.strip()


def _starter_test_sh():
    return """#!/usr/bin/env bash
set -euo pipefail
# 自动探测并执行项目测试门禁（可按项目演进随时替换）
if [ -f package.json ]; then
  [ -d node_modules ] || npm install --no-audit --no-fund >/dev/null
  if node -e 'const p=require("./package.json"); process.exit(p.scripts&&p.scripts.typecheck?0:1)'; then
    npm run typecheck
  fi
  if node -e 'const p=require("./package.json"); process.exit(p.scripts&&p.scripts.build?0:1)'; then
    npm run build
  fi
  TMP_OUT="$(mktemp)"
  trap 'rm -f "$TMP_OUT"' EXIT
  npm test 2>&1 | tee "$TMP_OUT"
  COUNT="$(python3 - "$TMP_OUT" <<'PY'
import re, sys
txt = open(sys.argv[1], encoding="utf-8", errors="replace").read()
for pat in (
    r"Tests\\s+(?:\\d+\\s+failed\\s*\\|\\s*)?(\\d+)\\s+passed",
    r"#\\s*pass\\s+(\\d+)",
    r"(\\d+)\\s+passed",
    r"Ran\\s+(\\d+)\\s+tests?",
):
    ms = re.findall(pat, txt)
    if ms:
        print(int(ms[-1]))
        sys.exit(0)
print(0)
PY
)"
  [ "${COUNT:-0}" -gt 0 ] || { echo "未检测到实际通过的测试项，请在 package.json 配置可运行单测的 test 脚本。" >&2; exit 1; }
  [ -n "${HOME_TEST_RESULTS:-}" ] && printf '{"test": %s}\\n' "$COUNT" > "$HOME_TEST_RESULTS"
  exit 0
fi
if [ -d tests ] && command -v python3 >/dev/null 2>&1; then
  TMP_OUT="$(mktemp)"
  trap 'rm -f "$TMP_OUT"' EXIT
  python3 -m unittest discover -s tests 2>&1 | tee "$TMP_OUT"
  COUNT="$(python3 - "$TMP_OUT" <<'PY'
import re, sys
txt = open(sys.argv[1], encoding="utf-8", errors="replace").read()
m = re.search(r"Ran\\s+(\\d+)\\s+tests?", txt)
print(int(m.group(1)) if m else 0)
PY
)"
  [ "${COUNT:-0}" -gt 0 ] || { echo "未检测到实际通过的 Python 单测。" >&2; exit 1; }
  [ -n "${HOME_TEST_RESULTS:-}" ] && printf '{"test": %s}\\n' "$COUNT" > "$HOME_TEST_RESULTS"
  exit 0
fi
echo "未检测到可执行的测试入口（例如 package.json 或 tests/），请先初始化项目与测试脚本。" >&2
exit 1
"""


def _bootstrap_local_origin(entry, work_name, target_branch=None):
    path = Path(entry["path"])
    top = _git_readonly(path, "rev-parse", "--show-toplevel")
    is_git = bool(top) and Path(top).resolve() == path
    if not is_git:
        _git_exec(path, "init", "-q", "-b", entry["defaultBranch"])
    branch = _git_readonly(path, "symbolic-ref", "--short", "HEAD") or entry["defaultBranch"] or "main"
    entry["defaultBranch"] = branch
    has_commit = bool(_git_readonly(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"))
    if not has_commit:
        gitignore = path / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text("node_modules/\ndist/\n.DS_Store\n*.log\n", encoding="utf-8")
            _git_exec(path, "add", ".gitignore")
            _git_exec(path, "commit", "-qm", "chore: initial repository scaffold", commit_identity=True)
        else:
            _git_exec(path, "commit", "--allow-empty", "-qm", "chore: initial commit", commit_identity=True)
    bare = ROOT / ".local" / "remotes" / work_name / f"{entry['name']}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    if not bare.exists():
        _git_exec(bare.parent, "init", "-q", "--bare", "-b", branch, str(bare))
    remote_url = str(bare)
    existing_origin = _git_readonly(path, "remote", "get-url", "origin")
    if existing_origin:
        _git_exec(path, "remote", "set-url", "origin", remote_url)
    else:
        _git_exec(path, "remote", "add", "origin", remote_url)
    _git_exec(path, "push", "-qu", "origin", f"HEAD:refs/heads/{branch}")
    _git_exec(path, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    if target_branch and target_branch != branch:
        _git_exec(path, "push", "-q", "origin", f"HEAD:refs/heads/{target_branch}")
        _git_exec(path, "fetch", "-q", "origin", f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}")
    entry["remote"] = remote_url
    return remote_url


def _parse_repo_spec(raw, mode, warnings, *, local_origin=False, work_name=None):
    require(isinstance(raw, str) and raw.strip() and "\0" not in raw, "仓库路径参数无效。")
    alias, sep, path_str = raw.partition("=")
    if not sep:
        alias, path_str = None, raw
    else:
        alias = alias.strip()
        require(bool(IDENTIFIER.fullmatch(alias)), f"无效的仓库别名：{alias}。")
    require(bool(path_str.strip()), "仓库路径不能为空。")
    path = Path(path_str.strip()).expanduser().resolve()
    require(path.is_dir(), f"目标仓库路径不存在或不是目录：{path}。", "NOT_FOUND")
    name = path.name
    require(bool(IDENTIFIER.fullmatch(name)), f"目录名不是合法的仓库标识：{name}。")
    alias = alias or re.sub(r"[^a-zA-Z0-9._-]+", "-", name).lower()
    require(bool(IDENTIFIER.fullmatch(alias)), f"无法从目录名生成合法别名：{name}。")

    top = _git_readonly(path, "rev-parse", "--show-toplevel")
    is_git = bool(top) and Path(top).resolve() == path
    remote = _git_readonly(path, "remote", "get-url", "origin") if is_git else ""
    needs_local_origin = False
    if not remote:
        if local_origin and mode == "active" and work_name:
            remote = str(ROOT / ".local" / "remotes" / work_name / f"{name}.git")
            needs_local_origin = True
        else:
            remote = f"https://example.invalid/{name}.git"
            warnings.append(
                f"{alias}: 未检测到 origin 远端地址，已填充占位值 {remote}；纯本地项目可加 --local-origin 自动建本地裸远端与门禁。"
                if is_git else
                f"{alias}: 目录尚不是 Git 仓库根，已填充占位远端 {remote}；纯本地项目可加 --local-origin 自动初始化。"
            )
    branch = ""
    if is_git:
        ref = _git_readonly(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if ref.startswith("origin/"):
            branch = ref[len("origin/"):]
        if not branch:
            branch = _git_readonly(path, "symbolic-ref", "--short", "HEAD")
    branch = branch or "main"
    entry = {
        "alias": alias,
        "name": name,
        "mode": mode,
        "path": str(path),
        "remote": remote,
        "defaultBranch": branch,
        "stack": _detect_stack(path),
        "contextFiles": _detect_context_files(path),
    }
    if needs_local_origin:
        entry["testPhases"] = ["test"]
    return entry, needs_local_origin


def _parse_dir_spec(raw, mode):
    require(isinstance(raw, str) and raw.strip() and "\0" not in raw, "目录资源路径参数无效。")
    alias, sep, path_str = raw.partition("=")
    if not sep:
        alias, path_str = None, raw
    else:
        alias = alias.strip()
        require(bool(IDENTIFIER.fullmatch(alias)), f"无效的资源别名：{alias}。")
    require(bool(path_str.strip()), "目录资源路径不能为空。")
    path = Path(path_str.strip()).expanduser().resolve()
    require(path.is_dir(), f"目标目录资源不存在或不是目录：{path}。", "NOT_FOUND")
    name = path.name
    require(bool(IDENTIFIER.fullmatch(name)), f"目录名不是合法的资源标识：{name}。")
    alias = alias or re.sub(r"[^a-zA-Z0-9._-]+", "-", name).lower()
    require(bool(IDENTIFIER.fullmatch(alias)), f"无法从目录名生成合法别名：{name}。")
    return {
        "alias": alias,
        "name": name,
        "kind": "dir",
        "mode": mode,
        "path": str(path),
    }


def _assert_clean_target(ws, name):
    require(name not in ws.works and name not in ws.broken, f"Work {name} 已存在。", "CONFLICT")
    work_dir = ROOT / "work" / name
    for rel in ("config/work.json", "config/repos.json", "config/resources.json", "config/workflow.json"):
        require(not safe(work_dir / rel).exists(), f"目标配置 work/{name}/{rel} 已存在。", "CONFLICT")
    if work_dir.exists() or work_dir.is_symlink():
        safe(work_dir)
        existing = ws._has_existing_records(work_dir)
        if existing:
            raise Error("CONFLICT", f"目标目录已存在历史工作记录（work/{name}/{existing}），请先核对。")
    return work_dir


def _default_env_readme(name):
    return (
        f"# {name} 本地环境与验证指南\n\n"
        "- 为 `active` 主力仓添加 `work/" + name + "/env/<repo-name>/local/test.sh`（可执行脚本）并在 `config/repos.json` 中配置 `testPhases` 后，即可启用 `./wf gate run` 与 `./wf gate push`。\n"
        "- 可复用的功能验收剧本放在 `work/" + name + "/env/<repo-name>/verification/<feature>/SKILL.md`。\n"
    )


def _replace_root(value, root_str):
    if isinstance(value, str):
        return value.replace("__HOME_ROOT__", root_str)
    if isinstance(value, list):
        return [_replace_root(item, root_str) for item in value]
    if isinstance(value, dict):
        return {k: _replace_root(v, root_str) for k, v in value.items()}
    return value


def _atomic_publish_work(work_dir, files):
    prefix = f"work/{work_dir.name}/"
    rel_files = []
    for rel, body in files.items():
        require(rel.startswith(prefix), "内部文件路径越界。")
        if rel.endswith(".json"):
            json.loads(body)
        rel_files.append((rel[len(prefix):], body))
    work_dir.parent.mkdir(parents=True, exist_ok=True)
    is_empty_dir = work_dir.is_dir() and not work_dir.is_symlink() and not any(work_dir.iterdir())
    if not work_dir.exists() or is_empty_dir:
        with tempfile.TemporaryDirectory(dir=work_dir.parent, prefix=f".{work_dir.name}.init-") as tmp:
            staged = Path(tmp) / work_dir.name
            staged.mkdir()
            for sub_rel, body in rel_files:
                target = staged / sub_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("w", encoding="utf-8") as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                if sub_rel.endswith(".sh"):
                    os.chmod(target, 0o755)
            if is_empty_dir:
                work_dir.rmdir()
            os.replace(staged, work_dir)
        return
    created_files, created_dirs = [], []
    try:
        for sub_rel, body in rel_files:
            target = work_dir / sub_rel
            missing_dirs = []
            cur = target.parent
            while cur != work_dir and not cur.exists():
                missing_dirs.append(cur)
                cur = cur.parent
            for d in reversed(missing_dirs):
                d.mkdir()
                created_dirs.append(d)
            existed = target.exists()
            publish(target, body)
            if sub_rel.endswith(".sh"):
                os.chmod(target, 0o755)
            if not existed:
                created_files.append(target)
    except Exception:
        for f in reversed(created_files):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        for d in reversed(created_dirs):
            try:
                d.rmdir()
            except OSError:
                pass
        raise


def init_work(ws, args, warnings):
    raw_name = (args.name or "").strip() if isinstance(args.name, str) else ""
    require(
        bool(raw_name),
        "请主动指定工作空间（Work）名称——Work 按公司、产品域或个人副业划分，同一 Work 下可管理多个协同仓库。"
        "示例：./wf init acme --repo-path backend=/path/to/api --repo-path web=/path/to/web",
    )
    name = slug(raw_name)
    require(not args.work or args.work == name, "两个 Work 参数不一致。")
    work_dir = _assert_clean_target(ws, name)

    pack = getattr(args, "pack", None) or "coding"
    wf_spec = packs.pack_workflow(pack, root=ROOT)
    default_spec = wf_spec.task_type(wf_spec.default_task_type)
    no_repo = bool(getattr(args, "no_repo", False))
    local_origin = bool(getattr(args, "local_origin", False))
    closed_loop = getattr(args, "closed_loop", None)
    protected_paths = list(getattr(args, "protected_path", None) or ())
    if protected_paths:
        require(bool(closed_loop), "--protected-path 须配合 --closed-loop <branch> 使用。")

    specs = [(raw, "active") for raw in (args.repo_path or [])] + [(raw, "reference") for raw in (args.ref_path or [])]
    dir_specs = [(raw, "active") for raw in (getattr(args, "dir_path", None) or [])] + [
        (raw, "reference") for raw in (getattr(args, "ref_dir_path", None) or [])
    ]
    if no_repo:
        require(not specs, "--no-repo 不能与 --repo-path 或 --ref-path 同时使用。")
        require(not local_origin, "--local-origin 不能与 --no-repo 同时使用。")
    if dir_specs and not specs and not no_repo and default_spec.requires_resource:
        raise Error(
            "INVALID_INPUT",
            f"当前 Pack ({pack}) 的默认任务需要代码仓库；请同时指定 --repo-path，或显式使用 --no-repo / --pack <无仓Pack>。",
        )
    repos, dirs, local_origin_repos = [], [], []
    seen_keys, seen_paths = set(), set()
    for raw, mode in specs:
        entry, needs_lo = _parse_repo_spec(raw, mode, warnings, local_origin=local_origin, work_name=name)
        conflict = seen_keys & {entry["alias"], entry["name"]}
        if conflict:
            raise Error("INVALID_INPUT", f"仓库名或别名重复：{sorted(conflict)[0]}。")
        require(entry["path"] not in seen_paths, f"仓库路径重复：{entry['path']}。")
        seen_keys.update((entry["alias"], entry["name"]))
        seen_paths.add(entry["path"])
        repos.append(entry)
        if needs_lo:
            local_origin_repos.append(entry)
    for raw, mode in dir_specs:
        entry = _parse_dir_spec(raw, mode)
        conflict = seen_keys & {entry["alias"], entry["name"]}
        if conflict:
            raise Error("INVALID_INPUT", f"资源名或别名重复：{sorted(conflict)[0]}。")
        require(entry["path"] not in seen_paths, f"资源路径重复：{entry['path']}。")
        seen_keys.update((entry["alias"], entry["name"]))
        seen_paths.add(entry["path"])
        dirs.append(entry)

    all_entries = [*repos, *dirs]
    if all_entries:
        parents = [Path(r["path"]).parent for r in all_entries]
        try:
            base_dir = Path(os.path.commonpath([str(p) for p in parents]))
        except ValueError:
            base_dir = parents[0]
    elif no_repo or not default_spec.requires_resource:
        base_dir = ROOT / "work" / name
    else:
        base_dir = ROOT / "work" / name / "repos"
        repos = [{
            "alias": "app",
            "name": "my-app",
            "mode": "reference",
            "path": str(base_dir / "my-app"),
            "remote": "https://example.invalid/my-app.git",
            "defaultBranch": "main",
            "stack": "Unknown",
            "contextFiles": [],
        }]
        warnings.append("未传入 --repo-path，已创建占位参考仓 app；接入真实仓库请编辑 config/repos.json 或使用 --repo-path 重新初始化新 Work。")

    work = {
        "schema": 1,
        "name": name,
        "rev": 1,
        "repos": [r["alias"] for r in repos],
        "status": "active",
        "created": now(),
    }
    if dirs:
        work["resources"] = [d["alias"] for d in dirs]
    if pack != "coding":
        work["pack"] = pack
    rules_body = packs.rules_template(pack, name, [*repos, *dirs], root=ROOT)

    workflow_override = None
    if closed_loop is not None:
        autonomy_cfg = {"mode": "closed-loop", "target_branch": closed_loop}
        if protected_paths:
            autonomy_cfg["protected_paths"] = protected_paths
        workflow_override = {"schema": 1, "autonomy": autonomy_cfg}
        merged_wf = packs.parse_workflow_dict(workflow_override, expected_pack=pack, base=wf_spec)
        packs.validate_autonomy_repos(merged_wf, repos)

    if repos:
        if args.worktree_dir:
            wt_path = Path(args.worktree_dir).expanduser()
            require(wt_path.is_absolute(), "--worktree-dir 必须是绝对路径。")
            worktree_base = wt_path
        elif local_origin_repos:
            worktree_base = ROOT / ".local" / "worktrees" / name
        else:
            worktree_base = base_dir / ".worktrees"
        if not args.dry_run and local_origin_repos:
            for entry in local_origin_repos:
                _bootstrap_local_origin(entry, name, target_branch=closed_loop)
        manifest = {
            "baseDir": str(base_dir),
            "worktreeBaseDir": str(worktree_base),
            "branchPolicy": {"style": "kebab-case", "disallowedPrefixes": [], "quickDeployPrefix": "dev/"},
        }
        if dirs:
            manifest["resources"] = [dict(r, kind="git") for r in repos] + dirs
            manifest_rel = f"work/{name}/config/resources.json"
        else:
            manifest["repos"] = repos
            manifest_rel = f"work/{name}/config/repos.json"
        files = {
            manifest_rel: json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            f"work/{name}/config/work.json": json.dumps(work, ensure_ascii=False, indent=2) + "\n",
            f"work/{name}/config/rules.md": rules_body,
            f"work/{name}/env/README.md": _default_env_readme(name),
        }
        for entry in local_origin_repos:
            files[f"work/{name}/env/{entry['name']}/local/test.sh"] = _starter_test_sh()
        if workflow_override is not None:
            files[f"work/{name}/config/workflow.json"] = json.dumps(workflow_override, ensure_ascii=False, indent=2) + "\n"
        note = (
            f"已初始化工作空间（Work）'{name}'（pack={pack}），当前管理 {len(repos)} 个仓库"
            + (f"与 {len(dirs)} 个目录资源。" if dirs else "。")
            + (f"已启用自治闭环 closed-loop（target_branch={closed_loop}）。" if closed_loop else "")
            + ("已为纯本地仓库自动建立本地裸远端与通用测试门禁，可直接开始交付。" if local_origin_repos else
               "一个 Work 对应一个独立空间（如某公司、产品域或个人副业），同一空间下的多个协同仓库（前后端/移动端等）"
               "可继续写入 config/repos.json 或 config/resources.json 并用 ./wf repo register / ./wf resource register 加入；不同业务域请另建独立 Work 隔离。"
               "未配置 testPhases 时可创建任务、使用独立 worktree 与代码审查，但 delivery 任务完成（task complete）与推送门禁（./wf gate run）需先在 config/repos.json 声明 testPhases 并补充可执行 local/test.sh。")
        )
    else:
        if args.worktree_dir:
            wt_path = Path(args.worktree_dir).expanduser()
            require(wt_path.is_absolute(), "--worktree-dir 必须是绝对路径。")
        manifest = {
            "baseDir": str(base_dir),
            "resources": dirs,
        }
        files = {
            f"work/{name}/config/resources.json": json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            f"work/{name}/config/work.json": json.dumps(work, ensure_ascii=False, indent=2) + "\n",
            f"work/{name}/config/rules.md": rules_body,
        }
        if workflow_override is not None:
            files[f"work/{name}/config/workflow.json"] = json.dumps(workflow_override, ensure_ascii=False, indent=2) + "\n"
        note = (
            f"已初始化无代码仓工作空间（Work）'{name}'（pack={pack}）"
            + (f"，已挂载 {len(dirs)} 个目录资源。" if dirs else "。") +
            "如需继续挂载本地素材或输出目录，可在 config/resources.json 中登记 kind='dir' 资源并用 ./wf resource register 加入；"
            "如需按本工作空间局部扩展阶段或门禁，可新增 config/workflow.json（未声明项自动继承自基础 Pack）。"
        )
    if not args.dry_run:
        _atomic_publish_work(work_dir, files)

    first_task_cmd = (
        f"./wf --work {name} task create --repo {repos[0]['alias']} --title '首个任务'"
        if repos else
        (f"./wf --work {name} doctor --strict" if default_spec.requires_resource
         else f"./wf --work {name} task create --title '首个任务'")
    )
    next_steps = [
        f"./wf --work {name} work show",
        f"./wf --work {name} doctor --local" if (specs or dir_specs) else f"./wf --work {name} doctor --strict",
        first_task_cmd,
    ]
    out = {
        "work": name,
        "pack": pack,
        "work_dir": f"work/{name}",
        "note": note,
        "repos": [{"alias": r["alias"], "name": r["name"], "mode": r["mode"], "stack": r["stack"]} for r in repos],
        "files": sorted(files),
        "next_steps": next_steps,
    }
    if dirs:
        out["resources"] = [{"alias": d["alias"], "name": d["name"], "kind": d["kind"], "mode": d["mode"]} for d in dirs]
    return out


def _demo_files(target_root, work_name):
    tpl_root = ROOT / "examples/demo"
    root_str = str(target_root)
    if (tpl_root / "config/repos.json").is_file() and (tpl_root / "config/work.json").is_file():
        repos_obj = _replace_root(json.loads((tpl_root / "config/repos.json").read_text(encoding="utf-8")), root_str)
        repos_raw = json.dumps(repos_obj, ensure_ascii=False, indent=2) + "\n"
        work_obj = json.loads((tpl_root / "config/work.json").read_text(encoding="utf-8"))
        rules_raw = (tpl_root / "config/rules.md").read_text(encoding="utf-8") if (tpl_root / "config/rules.md").is_file() else packs.rules_template("coding", work_name, [], root=ROOT)
        replay_raw = (tpl_root / "config/replays/synthetic-scope.json").read_text(encoding="utf-8") if (tpl_root / "config/replays/synthetic-scope.json").is_file() else json.dumps(DEFAULT_REPLAY, indent=2) + "\n"
        env_raw = (tpl_root / "env/README.md").read_text(encoding="utf-8") if (tpl_root / "env/README.md").is_file() else _default_env_readme(work_name)
    else:
        repos_obj = {
            "baseDir": f"{root_str}/examples/demo/repos",
            "worktreeBaseDir": f"{root_str}/tmp/demo-worktrees",
            "branchPolicy": {"style": "kebab-case", "disallowedPrefixes": [], "quickDeployPrefix": "dev/"},
            "repos": [
                {"alias": "backend", "name": "demo-backend", "mode": "reference", "path": f"{root_str}/examples/demo/repos/demo-backend",
                 "remote": "https://github.com/example/demo-backend.git", "defaultBranch": "main", "stack": "Python", "contextFiles": []},
                {"alias": "admin", "name": "demo-admin", "mode": "reference", "path": f"{root_str}/examples/demo/repos/demo-admin",
                 "remote": "https://github.com/example/demo-admin.git", "defaultBranch": "main", "stack": "TypeScript", "contextFiles": []},
            ],
        }
        repos_raw = json.dumps(repos_obj, ensure_ascii=False, indent=2) + "\n"
        work_obj = {"schema": 1, "name": work_name, "rev": 1, "repos": ["backend", "admin"], "status": "active",
                    "env": {"cross-repo": {"members": ["backend", "admin"]}}}
        rules_raw = packs.rules_template("coding", work_name, repos_obj["repos"], root=ROOT)
        replay_raw = json.dumps(DEFAULT_REPLAY, ensure_ascii=False, indent=2) + "\n"
        env_raw = _default_env_readme(work_name)
    work_obj["name"] = work_name
    work_obj["created"] = now()
    return {
        f"work/{work_name}/config/repos.json": repos_raw,
        f"work/{work_name}/config/work.json": json.dumps(work_obj, ensure_ascii=False, indent=2) + "\n",
        f"work/{work_name}/config/rules.md": rules_raw,
        f"work/{work_name}/config/replays/synthetic-scope.json": replay_raw,
        f"work/{work_name}/env/README.md": env_raw,
    }


def setup_demo(ws, args):
    name = slug(args.work or "demo")
    work_dir = _assert_clean_target(ws, name)
    files = _demo_files(ROOT, name)
    if not args.dry_run:
        _atomic_publish_work(work_dir, files)
    return {
        "mode": "setup",
        "work": name,
        "work_dir": f"work/{name}",
        "files": sorted(files),
        "next_steps": [
            f"./wf --work {name} doctor --strict",
            f"./wf --work {name} work show",
            f"./wf --work {name} dashboard",
        ],
    }


def run_demo_sandbox():
    with tempfile.TemporaryDirectory(prefix="wf-demo-") as tmp:
        sandbox = Path(tmp).resolve()
        shutil.copy2(ROOT / "wf", sandbox / "wf")
        shutil.copytree(ROOT / "scripts/workflow", sandbox / "scripts/workflow", ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "packs").is_dir():
            shutil.copytree(ROOT / "packs", sandbox / "packs", ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "scripts/workflow.json").is_file():
            shutil.copy2(ROOT / "scripts/workflow.json", sandbox / "scripts/workflow.json")
        for rel, body in _demo_files(sandbox, "demo").items():
            target = sandbox / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        env["WF_WORK"] = "demo"

        def invoke(cmd_args, payload=None, expect_code=0):
            p = subprocess.run(
                [str(sandbox / "wf"), *cmd_args],
                cwd=sandbox, input=payload, text=True, capture_output=True, env=env, timeout=15,
            )
            require(p.returncode == expect_code, f"演示步骤执行失败：{' '.join(cmd_args)}", "UNAVAILABLE")
            return json.loads(p.stdout)

        steps = []
        shown = invoke(["work", "show"])["result"]
        steps.append(dict(step="work_show", command="./wf --work demo work show",
                          summary=f"加载演示空间 {shown['name']}，含 {len(shown['repo_details'])} 个示例仓库与资源清单"))

        case_payload = json.dumps({
            "body": "按同一快照统计 Scope 查询总量和超时次数。",
            "rules": {"metric": "scope_timeout", "snapshot": "sample-v1", "min_samples": 100, "max_rate": 0.02},
        }, ensure_ascii=False)
        case_id = invoke(
            ["case", "create", "--repo", "backend", "--tag", "scope", "--title", "Scope 超时比例", "--input", "-"],
            payload=case_payload,
        )["result"]["id"]
        invoke(["case", "validate", case_id])
        invoke(["case", "publish", case_id, "--rev", "1"])
        invoke(["case", "suite", "scope-demo", "--case", f"{case_id}@1"])
        steps.append(dict(step="case_and_suite", command=f"./wf case suite scope-demo --case {case_id}@1",
                          summary=f"创建、校验并冻结用例 {case_id}@1 与套件 scope-demo@1（阈值 < 2%）"))

        task_id = invoke([
            "task", "create", "--repo", "backend", "--type", "replay", "--title", "Scope 离线回测演示",
            "--candidate", "first", "--link", f"{case_id}@1", "--acceptance", "超时率严格低于 2%",
        ])["result"]["id"]
        steps.append(dict(step="task_create", command=f"./wf task create --repo backend --type replay --candidate first --link {case_id}@1",
                          summary=f"建立回测任务 {task_id}（状态 active，可直接进入验证）"))

        first_ver = invoke([
            "verify", "run", "--task", task_id, "--baseline", "base", "--dataset", "synthetic-scope",
            "--config", "synthetic-v1", "--suite", "scope-demo@1",
        ], expect_code=4)["result"]
        steps.append(dict(step="verify_first_blocked", command="./wf verify run --dataset synthetic-scope --suite scope-demo@1",
                          summary=f"候选 first（20/1000 = 2.0%）踩严格上界被门禁拦住（status={first_ver['status']}，{first_ver['id']}）"))

        invoke(["task", "advance", task_id, "--candidate", "second", "--rev", "1"])
        second_ver = invoke([
            "verify", "run", "--task", task_id, "--baseline", "base", "--dataset", "synthetic-scope",
            "--config", "synthetic-v1", "--suite", "scope-demo@1",
        ])["result"]
        cmp_res = invoke(["verify", "compare", first_ver["id"], second_ver["id"]])["result"]
        rate_item = next(iter((cmp_res.get("rates") or {}).values()), None)
        delta = round(rate_item["delta"], 6) if rate_item else None
        steps.append(dict(step="verify_second_and_compare", command=f"./wf verify compare {first_ver['id']} {second_ver['id']}",
                          summary=f"切换候选 second（5/1000 = 0.5%）验收通过（status={second_ver['status']}，较 first 变化 {delta}）"))

        chk = invoke(["task", "check", task_id])["result"]
        done = invoke(["task", "complete", task_id, "--rev", "2"])["result"]
        steps.append(dict(step="task_complete", command=f"./wf task complete {task_id} --rev 2",
                          summary=f"task check ready={chk['ready']}，任务 {task_id} 闭环完成（status={done['status']}）"))

        return {
            "mode": "sandbox",
            "isolated": True,
            "steps": steps,
            "highlights": {
                "case": f"{case_id}@1",
                "task": task_id,
                "first_verify": {"id": first_ver["id"], "status": first_ver["status"]},
                "second_verify": {"id": second_ver["id"], "status": second_ver["status"]},
                "rate_delta": delta,
                "final_status": done["status"],
            },
            "next_steps": [
                "./wf demo --setup  # 在 work/demo 落地可交互示例空间（内含 backend + admin 双仓）",
                "./wf init acme --repo-path backend=/path/to/api --repo-path web=/path/to/web  # 按你的公司/产品域命名 Work 并挂载多个协同仓库",
                "./wf doctor  # 检查当前环境与 Work 配置",
            ],
        }


def framework_doctor():
    fts5 = False
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE _probe USING fts5(body, tokenize='trigram')")
        fts5 = True
        conn.close()
    except sqlite3.Error:
        fts5 = False
    git_ver = _git_readonly(ROOT, "--version")
    return {
        "mode": "framework-only",
        "isolation": "local-unenforced",
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "fts5": fts5,
        "git": {"available": bool(git_ver), "version": git_ver},
        "works": [],
        "next_steps": [
            "./wf demo  # 零污染 3 秒体验完整多仓工作空间闭环",
            "./wf demo --setup  # 在 work/demo 创建可交互示例空间",
            "./wf init acme --repo-path backend=/path/to/api --repo-path web=/path/to/web  # 按你的公司/产品域命名 Work 并接入多个协同仓库",
        ],
    }
