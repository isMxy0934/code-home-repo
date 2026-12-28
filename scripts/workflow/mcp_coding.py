"""coding Pack 专属 MCP 扩展（worktree / 异步 gate / coding 字段与诊断投影）。

通过读取 packs/<pack>/workflow.json 声明动态判断是否启用，不硬编码 Pack 名称，
确保非代码 Pack（如 media）会话零工具与字段膨胀。
"""
import json
from pathlib import Path

from .core import Error

RISK_ENUM = [
    "cross_repo", "database", "public_api", "auth", "critical_business",
    "performance", "reliability", "replay", "rollout", "production_observation", "explicit",
]

CODING_TASK_CREATE_PROPERTIES = {
    "level": {"type": "string", "enum": ["light", "standard"], "description": "coding 可选风险分级（light / standard）。"},
    "risks": {"type": "array", "items": {"type": "string", "enum": RISK_ENUM}, "description": "coding 可选风险因子列表。"},
    "prs": {"type": "array", "items": {"type": "string"}, "description": "coding 可选关联 PR（正整数如 1526 或 repo#num）。"},
}

CODING_TASK_ADVANCE_PROPERTIES = {
    "env": {"type": "string", "enum": ["local", "test", "dev", "sat", "prod"], "description": "切换验收环境（会刷新旧证据）。"},
    "candidate": {"type": "string", "description": "绑定候选版本标识。"},
    "branch": {"type": "string", "description": "更新分支名。"},
    "prs": {"type": "array", "items": {"type": "string"}, "description": "关联或更新 PR（正整数或 repo#num），advance/deliver/complete 均可用。"},
    "add_repos": {"type": "array", "items": {"type": "string"}, "description": "advance 可选追加本 Work 已注册仓库别名。"},
    "level": {"type": "string", "enum": ["light", "standard"], "description": "调整任务风险分级。"},
    "risks": {"type": "array", "items": {"type": "string", "enum": RISK_ENUM}, "description": "补充风险因子。"},
    "review": {"type": "string", "enum": ["pass", "blocked"], "description": "回写代码审查结论（需配 reviewer 与 review_of）。"},
    "reviewer": {"type": "string", "description": "独立审查会话标识（配合 review 必填）。"},
    "review_of": {"type": "string", "description": "派发审查时的目标 binding_id（配合 review/waive_review 必填）。"},
    "resolve_review": {"type": "string", "description": "复核误报阻塞的原审查者 ID（需配新独立会话 review='pass' 与 decision）。"},
    "waive_review": {"type": "string", "description": "经 Owner 批准显式豁免误报阻塞的原审查者 ID（需配 review_of 与 decision）。"},
    "trees": {"type": "array", "items": {"type": "string"}, "description": "已提交工作树路径列表（单仓传 PATH，跨仓传 ALIAS=PATH）。"},
    "deployed_at": {"type": "string", "description": "实际部署时间（带时区 ISO 8601）。"},
    "deploy_version": {"type": "string", "description": "实际部署版本或合并 SHA。"},
    "deploy_source": {"type": "string", "description": "可核验部署来源标识（如 PR/CI 构建号）。"},
    "deploy_note": {"type": "string", "description": "部署版本与受测版本不一致时的说明。"},
    "note": {"type": "string", "description": "deliver 专属：追加事后交付/上线备注。"},
}


def supports_coding_tools(root, pack_filter=None, *, pack_has_guard_fn=None):
    """按 Pack workflow.json 声明动态判断是否启用 coding 工具与字段。"""
    checker = pack_has_guard_fn or _pack_has_guard
    if pack_filter:
        return checker(root, pack_filter, "git_gate")
    packs_dir = Path(root) / "packs"
    if not packs_dir.is_dir() or packs_dir.is_symlink():
        return False
    for entry in packs_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."):
            if checker(root, entry.name, "git_gate"):
                return True
    return False


def _pack_has_guard(root, pack_name, guard_name):
    wf_file = Path(root) / "packs" / pack_name / "workflow.json"
    if not wf_file.is_file() or wf_file.is_symlink():
        return False
    try:
        cfg = json.loads(wf_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    for tspec in (cfg.get("task_types") or {}).values():
        if guard_name in (tspec.get("complete_guards") or ()):
            return True
    return False


def coding_check_hint(action_name, *, work_name, task_id, rev):
    if action_name == "gate_run":
        return {
            "mcp_tool": "workhub_gate",
            "mcp_args": {"work": work_name, "action": "start", "alias": "<repo-alias>", "tree": "<worktree-path>", "task_id": task_id},
        }
    if action_name == "code_review":
        return {
            "mcp_tool": "workhub_context",
            "mcp_args": {"work": work_name, "task": task_id, "view": "review", "trees": ["<worktree-path>"]},
        }
    if action_name == "pin_deployment":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {
                "work": work_name, "action": "advance", "task_id": task_id, "rev": rev,
                "stage": "observing", "env": "prod", "deployed_at": "<ISO8601>", "deploy_source": "<source>",
            },
        }
    if action_name == "align_env":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "advance", "task_id": task_id, "rev": rev, "env": "<env>"},
        }
    return None


def coding_tool_specs(*, default_work=None):
    work_desc = (
        f"目标 Work 短名（可省略，默认已绑定 '{default_work}'）。"
        if default_work else "目标 Work 短名（如 acme / demo）；未提供 cwd 时必填。"
    )
    wt_req = ["action"] if default_work else ["action"]
    gate_req = ["action"]
    return [
        {
            "name": "workhub_worktree",
            "description": (
                "受控管理 coding Work 的独立 Git worktree（list / add / remove / prune）。"
                "自动校验 branchPolicy 与 reference 仓禁写红线；仅用于本地 WorkHub 托管仓库。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": wt_req,
                "properties": {
                    "action": {"type": "string", "enum": ["list", "add", "remove", "prune"], "description": "动作（必填）。"},
                    "work": {"type": "string", "description": work_desc},
                    "cwd": {"type": "string", "description": "当前业务仓绝对路径（与 work 二选一）。"},
                    "alias": {"type": "string", "description": "仓库别名（add / remove 必填，如 backend / admin）。"},
                    "target": {"type": "string", "description": "分支名或 worktree 路径（add / remove 必填）。"},
                    "task_id": {"type": "string", "description": "可选：关联任务 ID（add 时自动绑定分支）。"},
                    "dry_run": {"type": "boolean", "description": "仅校验参数，不执行外部工具。"},
                },
            },
        },
        {
            "name": "workhub_gate",
            "description": (
                "受控执行 coding 仓库测试门禁与推送：start（异步后台进程组启动 gate run，毫秒级返回 job_id 防超时）、"
                "status（查询实时进度与最终 VER-* 收据）、cancel（安全终止进程组）、check（核验当前分支门禁状态）、"
                "push（须经人工明确授权后执行门禁推送）。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": gate_req,
                "properties": {
                    "action": {"type": "string", "enum": ["start", "status", "cancel", "check", "push"], "description": "动作（必填）。"},
                    "work": {"type": "string", "description": work_desc},
                    "cwd": {"type": "string", "description": "当前业务仓绝对路径（与 work 二选一）。"},
                    "job_id": {"type": "string", "description": "status（可选，省略则列全部作业）/ cancel（必填）的作业 ID。"},
                    "alias": {"type": "string", "description": "start / check / push 必填仓库别名（如 backend / admin）。"},
                    "tree": {"type": "string", "description": "start / check / push 必填工作树绝对路径。"},
                    "task_id": {"type": "string", "description": "可选：关联任务 ID。"},
                    "target": {"type": "string", "description": "push 可选远端目标分支。"},
                    "unit_only": {"type": "boolean", "description": "start 可选：仅跑 lightTestPhases（单测快车道）。"},
                    "module": {"type": "string", "description": "start 可选模块过滤。"},
                    "it_module": {"type": "string", "description": "start 可选集成测试模块。"},
                    "feature": {"type": "string", "description": "start 可选 feature 过滤。"},
                    "fork_count": {"type": "string", "description": "start 可选并发数。"},
                    "offline": {"type": "boolean"},
                    "full_compile": {"type": "boolean"},
                    "clean": {"type": "boolean"},
                    "fresh_db": {"type": "boolean"},
                    "review": {"type": "string", "enum": ["pass", "blocked"], "description": "start 可选附带代码审查结论。"},
                    "reviewer": {"type": "string"},
                    "review_of": {"type": "string"},
                    "dry_run": {"type": "boolean", "description": "仅校验参数，不启动外部门禁或推送。"},
                },
            },
        },
    ]


def handle_worktree(svc, args, helpers):
    if svc.profile == "review":
        raise Error("FORBIDDEN", "review profile 禁止工作树操作。")
    helpers["check_keys"](args, {"action", "work", "cwd", "alias", "target", "task_id", "dry_run"}, required=("action",))
    ws = svc._workspace()
    target_work = svc._resolve_target_work(
        ws,
        work=helpers["cli_token"](args, "work"),
        cwd=helpers["str_arg"](args, "cwd", max_len=1024),
    )
    action = helpers["str_arg"](args, "action", required=True)
    if action not in ("list", "add", "remove", "prune"):
        raise Error("INVALID_INPUT", "worktree action 仅允许 list、add、remove 或 prune。")
    argv = ["--work", target_work, "worktree", action]
    alias = helpers["cli_token"](args, "alias")
    target = helpers["cli_token"](args, "target", max_len=1024)
    task_id = helpers["cli_token"](args, "task_id")
    if action in ("add", "remove"):
        if not alias:
            raise Error("INVALID_INPUT", f"worktree {action} 必须提供 alias 参数。", missing=["alias"])
        if not target:
            raise Error("INVALID_INPUT", f"worktree {action} 必须提供 target（分支名）参数。", missing=["target"])
        if action == "add" and task_id:
            argv.extend(["--task", task_id])
        if helpers["bool_arg"](args, "dry_run", default=False):
            argv.append("--dry-run")
        argv.extend([alias, target])
    else:
        if helpers["bool_arg"](args, "dry_run", default=False):
            argv.append("--dry-run")
        if alias:
            argv.append(alias)
    return svc._run_wf(argv)


def handle_gate(svc, jobs, args, helpers):
    if svc.profile == "review":
        raise Error("FORBIDDEN", "review profile 禁止门禁操作。")
    helpers["check_keys"](
        args,
        {
            "action", "work", "cwd", "job_id", "alias", "tree", "task_id", "target",
            "unit_only", "module", "it_module", "feature", "fork_count", "offline",
            "full_compile", "clean", "fresh_db", "review", "reviewer", "review_of", "dry_run",
        },
        required=("action",),
    )
    action = helpers["str_arg"](args, "action", required=True)
    if action not in ("start", "status", "cancel", "check", "push"):
        raise Error("INVALID_INPUT", "gate action 仅允许 start、status、cancel、check 或 push。")

    if action == "status":
        job_id = helpers["cli_token"](args, "job_id")
        if job_id is None:
            return helpers["ok"]({"jobs": jobs.status()})
        snap = jobs.status(job_id)
        if snap is None:
            raise Error("NOT_FOUND", f"找不到门禁作业：{job_id}。")
        return helpers["ok"](snap, work=snap["meta"].get("work"))

    if action == "cancel":
        job_id = helpers["cli_token"](args, "job_id", required=True)
        snap = jobs.cancel(job_id)
        if snap is None:
            raise Error("NOT_FOUND", f"找不到门禁作业：{job_id}。")
        return helpers["ok"](snap, work=snap["meta"].get("work"))

    ws = svc._workspace()
    target_work = svc._resolve_target_work(
        ws,
        work=helpers["cli_token"](args, "work"),
        cwd=helpers["str_arg"](args, "cwd", max_len=1024),
    )
    alias = helpers["cli_token"](args, "alias", required=True)
    tree = helpers["str_arg"](args, "tree", required=True, max_len=1024)
    if not Path(tree).is_absolute():
        raise Error("INVALID_INPUT", "tree 必须是工作树绝对路径。")
    task_id = helpers["cli_token"](args, "task_id")
    dry_run = helpers["bool_arg"](args, "dry_run", default=False)

    if action in ("check", "push"):
        argv = ["--work", target_work, "gate", action]
        if dry_run:
            argv.append("--dry-run")
        if task_id:
            argv.extend(["--task", task_id])
        if action == "push":
            tgt = helpers["cli_token"](args, "target")
            if tgt:
                argv.extend(["--target", tgt])
        argv.extend([alias, tree])
        return svc._run_wf(argv)

    # action == "start"
    argv = ["--work", target_work, "gate", "run"]
    if dry_run:
        argv.append("--dry-run")
    if task_id:
        argv.extend(["--task", task_id])
    for flag_key, cli_flag in (
        ("review", "--review"),
        ("reviewer", "--reviewer"),
        ("review_of", "--review-of"),
        ("module", "--module"),
        ("it_module", "--it-module"),
        ("feature", "--feature"),
        ("fork_count", "--fork-count"),
    ):
        val = helpers["cli_token"](args, flag_key)
        if val is not None:
            argv.extend([cli_flag, val])
    for bool_key, cli_flag in (
        ("unit_only", "--unit-only"),
        ("offline", "--offline"),
        ("full_compile", "--full-compile"),
        ("clean", "--clean"),
        ("fresh_db", "--fresh-db"),
    ):
        if helpers["bool_arg"](args, bool_key, default=False):
            argv.append(cli_flag)
    argv.extend([alias, tree])

    if dry_run:
        return svc._run_wf(argv)

    cmd, env = svc._build_wf_command(argv)
    snap = jobs.start(
        cmd,
        cwd=svc.root,
        env=env,
        meta={"work": target_work, "alias": alias, "tree": tree, "task_id": task_id, "unit_only": helpers["bool_arg"](args, "unit_only", default=False)},
    )
    return helpers["ok"](snap, work=target_work)
