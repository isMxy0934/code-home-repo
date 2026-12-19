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
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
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


def _parse_repo_spec(raw, mode, warnings):
    require(isinstance(raw, str) and raw.strip() and "\0" not in raw, "仓库路径参数无效。")
    alias, sep, path_str = raw.partition("=")
    if not sep:
        alias, path_str = None, raw
    else:
        alias = alias.strip()
        require(bool(IDENTIFIER.fullmatch(alias)), f"无效的仓库别名：{alias}。")
    path = Path(path_str.strip()).expanduser().resolve()
    require(path.is_dir(), f"目标仓库路径不存在或不是目录：{path}。", "NOT_FOUND")
    name = path.name
    require(bool(IDENTIFIER.fullmatch(name)), f"目录名不是合法的仓库标识：{name}。")
    alias = alias or re.sub(r"[^a-zA-Z0-9._-]+", "-", name).lower()
    require(bool(IDENTIFIER.fullmatch(alias)), f"无法从目录名生成合法别名：{name}。")

    top = _git_readonly(path, "rev-parse", "--show-toplevel")
    is_git = bool(top) and Path(top).resolve() == path
    remote = _git_readonly(path, "remote", "get-url", "origin") if is_git else ""
    if not remote:
        remote = f"https://example.invalid/{name}.git"
        warnings.append(
            f"{alias}: 未检测到 origin 远端地址，已填充占位值 {remote}，请按需在 config/repos.json 中更新。"
            if is_git else
            f"{alias}: 目录尚不是 Git 仓库根，已填充占位远端 {remote}。"
        )
    branch = ""
    if is_git:
        ref = _git_readonly(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if ref.startswith("origin/"):
            branch = ref[len("origin/"):]
        if not branch:
            branch = _git_readonly(path, "symbolic-ref", "--short", "HEAD")
    branch = branch or "main"
    return {
        "alias": alias,
        "name": name,
        "mode": mode,
        "path": str(path),
        "remote": remote,
        "defaultBranch": branch,
        "stack": _detect_stack(path),
        "contextFiles": _detect_context_files(path),
    }


def _assert_clean_target(ws, name):
    require(name not in ws.works and name not in ws.broken, f"Work {name} 已存在。", "CONFLICT")
    work_dir = ROOT / "work" / name
    for rel in ("config/work.json", "config/repos.json"):
        require(not safe(work_dir / rel).exists(), f"目标配置 work/{name}/{rel} 已存在。", "CONFLICT")
    if work_dir.exists() or work_dir.is_symlink():
        safe(work_dir)
        existing = ws._has_existing_records(work_dir)
        if existing:
            raise Error("CONFLICT", f"目标目录已存在历史工作记录（work/{name}/{existing}），请先核对。")
    return work_dir


def _default_rules_md(name, repos):
    lines = [
        f"# {name} 项目专属规则",
        "",
        "> 本文件由 `./wf init` 生成，记录该 Work 的代码风格、改动边界与工具路由；Agent 通过 `./wf work show` 或 `./wf task context` 自动读取。",
        "",
        "## 仓库与改动边界",
    ]
    for r in repos:
        role = "主力开发仓" if r["mode"] == "active" else "只读参考仓"
        lines.append(f"- `{r['name']}`（别名 `{r['alias']}`，{role}，{r['stack']}）：补充该仓的接口兼容性、测试与改动红线。")
    lines.extend([
        "",
        "## 工具选择（按需替换为本项目实际工具）",
        "",
        "| 使用场景 | 首选工具 | 备用方式与约束 |",
        "| --- | --- | --- |",
        "| 日志查询与巡检 | （如 Datadog / Grafana / CloudWatch） | 只读查询，限定服务、环境与时间窗 |",
        "| 数据库查数 | （如 DBX MCP / 只读数据库客户端） | 仅允许单条 SELECT 与普通 EXPLAIN，大表带 LIMIT |",
        "| CI/CD 构建与部署 | （如 GitHub Actions / CircleCI / GitLab CI） | 优先官方 CLI 查状态，失败时再查日志 |",
        "| 本地 / 远端 Web 验收 | （如内置浏览器 / Playwright / 授权浏览器） | 缺工具时明确报告阻塞，禁止自行安装或越权 |",
        "",
    ])
    return "\n".join(lines)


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

    specs = [(raw, "active") for raw in (args.repo_path or [])] + [(raw, "reference") for raw in (args.ref_path or [])]
    repos = []
    seen_keys, seen_paths = set(), set()
    for raw, mode in specs:
        entry = _parse_repo_spec(raw, mode, warnings)
        conflict = seen_keys & {entry["alias"], entry["name"]}
        if conflict:
            raise Error("INVALID_INPUT", f"仓库名或别名重复：{sorted(conflict)[0]}。")
        require(entry["path"] not in seen_paths, f"仓库路径重复：{entry['path']}。")
        seen_keys.update((entry["alias"], entry["name"]))
        seen_paths.add(entry["path"])
        repos.append(entry)

    if repos:
        parents = [Path(r["path"]).parent for r in repos]
        try:
            base_dir = Path(os.path.commonpath([str(p) for p in parents]))
        except ValueError:
            base_dir = parents[0]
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

    if args.worktree_dir:
        wt_path = Path(args.worktree_dir).expanduser()
        require(wt_path.is_absolute(), "--worktree-dir 必须是绝对路径。")
        worktree_base = wt_path
    else:
        worktree_base = base_dir / ".worktrees"

    manifest = {
        "baseDir": str(base_dir),
        "worktreeBaseDir": str(worktree_base),
        "branchPolicy": {"style": "kebab-case", "disallowedPrefixes": [], "quickDeployPrefix": "dev/"},
        "repos": repos,
    }
    work = {
        "schema": 1,
        "name": name,
        "rev": 1,
        "repos": [r["alias"] for r in repos],
        "status": "active",
        "created": now(),
    }
    files = {
        f"work/{name}/config/repos.json": json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        f"work/{name}/config/work.json": json.dumps(work, ensure_ascii=False, indent=2) + "\n",
        f"work/{name}/config/rules.md": _default_rules_md(name, repos),
        f"work/{name}/env/README.md": _default_env_readme(name),
    }
    if not args.dry_run:
        _atomic_publish_work(work_dir, files)

    next_steps = [
        f"./wf --work {name} work show",
        f"./wf --work {name} doctor --local" if specs else f"./wf --work {name} doctor --strict",
        f"./wf --work {name} task create --repo {repos[0]['alias']} --title '首个任务'",
    ]
    return {
        "work": name,
        "work_dir": f"work/{name}",
        "note": (
            f"已初始化工作空间（Work）'{name}'，当前管理 {len(repos)} 个仓库。"
            "一个 Work 对应一个独立空间（如某公司、产品域或个人副业），同一空间下的多个协同仓库（前后端/移动端等）"
            "可继续写入 config/repos.json 并用 ./wf repo register 加入；不同业务域请另建独立 Work 隔离。"
            "未配置 testPhases 时日常任务、独立 worktree 与代码审查均可正常使用；需要启用确定性推送门禁（./wf gate run）时再按需补充 local/test.sh 与 testPhases。"
        ),
        "repos": [{"alias": r["alias"], "name": r["name"], "mode": r["mode"], "stack": r["stack"]} for r in repos],
        "files": sorted(files),
        "next_steps": next_steps,
    }


def _demo_files(target_root, work_name):
    tpl_root = ROOT / "examples/demo"
    root_str = str(target_root)
    if (tpl_root / "config/repos.json").is_file() and (tpl_root / "config/work.json").is_file():
        repos_obj = _replace_root(json.loads((tpl_root / "config/repos.json").read_text(encoding="utf-8")), root_str)
        repos_raw = json.dumps(repos_obj, ensure_ascii=False, indent=2) + "\n"
        work_obj = json.loads((tpl_root / "config/work.json").read_text(encoding="utf-8"))
        rules_raw = (tpl_root / "config/rules.md").read_text(encoding="utf-8") if (tpl_root / "config/rules.md").is_file() else _default_rules_md(work_name, [])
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
        rules_raw = _default_rules_md(work_name, repos_obj["repos"])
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
                          summary=f"加载演示空间 {shown['name']}，含 {len(shown['repo_details'])} 个示例仓库与专属规则"))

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
        invoke(["task", "advance", task_id, "--stage", "verifying", "--rev", "1"])
        steps.append(dict(step="task_create", command=f"./wf task create --repo backend --type replay --candidate first --link {case_id}@1",
                          summary=f"建立回测任务 {task_id} 并推进至 verifying 阶段"))

        first_ver = invoke([
            "verify", "run", "--task", task_id, "--baseline", "base", "--dataset", "synthetic-scope",
            "--config", "synthetic-v1", "--suite", "scope-demo@1",
        ], expect_code=4)["result"]
        steps.append(dict(step="verify_first_blocked", command="./wf verify run --dataset synthetic-scope --suite scope-demo@1",
                          summary=f"候选 first（20/1000 = 2.0%）踩严格上界被门禁拦住（status={first_ver['status']}，{first_ver['id']}）"))

        invoke(["task", "advance", task_id, "--candidate", "second", "--rev", "2"])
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
        done = invoke(["task", "complete", task_id, "--rev", "3"])["result"]
        steps.append(dict(step="task_complete", command=f"./wf task complete {task_id} --rev 3",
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
