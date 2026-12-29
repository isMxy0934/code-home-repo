"""WorkHub 本地 MCP 工具服务层。

设计原则：
- 强类型 Schema（含 required、enum、additionalProperties=false）与运行时二次校验；
- 复用现有 ./wf --json 契约与核心引擎，通过受控子进程（shell=False、独立管道）隔离 stdout 与锁；
- 隐藏 WorkHub 内部存储路径，仅保留业务 Agent 必需的获授权资源路径；
- --profile review 在服务端硬隔离非盲审上下文、搜索与全部写工具。
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time

from . import mcp_coding, packs, registry
from .core import ROOT as DEFAULT_ROOT, Error, require
from .mcp_jobs import GateJobManager
from .mcp_stdio import McpServer
from .workspace import Workspace

SERVER_NAME = "workhub"
SERVER_VERSION = "0.1.0"

RECORD_KINDS_ALL = ("task", "plan", "issue", "idea", "case", "suite", "verify", "feedback")
RECORD_KINDS_REVIEW = ("plan", "case", "suite")
ID_PREFIX_TO_KIND = {
    "TASK-": "task",
    "ISS-": "issue",
    "PLAN-": "plan",
    "CASE-": "case",
    "VER-": "verify",
    "IDEA-": "idea",
    "FB-": "feedback",
}
ALLOWED_COMPANION_SUFFIXES = (".md", ".txt", ".json", ".yaml", ".yml")
MAX_READ_BYTES = 131072
CLI_TIMEOUT_SECONDS = 60

CORE_RULES_DISTILLED = (
    "WorkHub 核心铁律（MCP 透明模式）：\n"
    "1. 读写边界分明：\n"
    "   - 受管工作记录（tasks/、plans/、issues/、ideas/、cases/、suites/、summaries/、config/ 及 SQLite 索引）严禁直接读写底层文件，一律通过 workhub_* 工具操作；\n"
    "   - 业务代码与创作产物（output_dirs 下的 drafts/、ready/ 或已授权 active/reference 资源目录内的源码、文稿、配图）属于业务资产，直接使用客户端本地文件/图像工具读写，定稿时通过 workhub_task_action(action='advance', artifacts=[...]) 锁定快照。\n"
    "2. 技能正文一律通过 workhub_read(target='skill', skill_name=...) 读取；技能中出现的 `./wf ...` 命令在本环境中对应 workhub_* 工具调用。\n"
    "3. 权限边界：active 资源仅在获准范围内写入；reference 资源只读，未经明确指令严禁修改或建工作树；严禁读取/复制任何 .env* 或密钥凭证。\n"
    "4. 事实归属与脱敏：acceptance 仅写事前客观验收条件；conclusion/verify 记事后交付事实；仅保存脱敏摘要。\n"
    "5. 授权不连带：方案确认（plan confirm）、人工签收（signoff）、结案（complete）、归档与对外发布均须用户明确授权，严禁越权代签。\n"
    "6. 独立盲审仅使用 review 视角（workhub_context view='review' 与 plan view='review'），严禁回退读取普通上下文或历史审查结论。"
)

DEFAULT_INSTRUCTIONS = (
    "WorkHub 本地个人工作流中枢（支持 coding 软件研发与 media 内容创作）。\n"
    "正向触发：在本地项目或创作空间开工、切换 Work、读取个人/Pack/Work 规则与风格技能（如 style-*）、"
    "查看待办/历史方案或推进本地任务状态时，优先调用 workhub_context（传 work 或当前项目绝对路径 cwd）；"
    "不确定项目归属时先调用 workhub_resolve。\n"
    "负向边界：外部团队工单用 Linear/Jira，代码托管 PR/Issue 用 GitHub，CI 流水线用 CircleCI，线上监控日志用 Datadog；"
    "不要将本工具当作这些外部系统的替代品。若 cwd 未注册到任何 WorkHub Work，请静默忽略本服务。"
)

REVIEW_INSTRUCTIONS = (
    "WorkHub 独立盲审只读通道（review profile）。仅允许获取指定任务的盲审视角上下文、冻结方案快照、锁定用例及盲审所需技能；"
    "所有非盲审读取、历史检索与写操作均已被服务端物理禁用。"
)

_ENV_KEEP_KEYS = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TMPDIR", "TEMP", "TMP", "SHELL", "TERM",
    "SSH_AUTH_SOCK", "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)


def _ok(data, *, work=None, warnings=None, dry_run=False):
    return {
        "api_version": 1,
        "ok": True,
        "work": work,
        "dry_run": bool(dry_run),
        "result": data,
        "warnings": list(warnings or ()),
        "error": None,
    }


def _err(code, message, *, work=None, warnings=None, **details):
    err_obj = {"code": code, "message": message}
    err_obj.update(details)
    return {
        "api_version": 1,
        "ok": False,
        "work": work,
        "dry_run": False,
        "result": None,
        "warnings": list(warnings or ()),
        "error": err_obj,
    }


def _check_keys(args, allowed, *, required=()):
    if not isinstance(args, dict):
        raise Error("INVALID_INPUT", "参数必须是 JSON 对象。")
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise Error("INVALID_INPUT", f"存在未允许的参数：{', '.join(extra)}。", allowed=sorted(allowed))
    missing = [k for k in required if k not in args or args[k] is None or args[k] == ""]
    if missing:
        raise Error("INVALID_INPUT", f"缺少必填参数：{', '.join(missing)}。", missing=missing)


def _str_arg(args, key, *, required=False, allow_empty=False, max_len=256):
    if key not in args or args[key] is None:
        if required:
            raise Error("INVALID_INPUT", f"缺少必填参数：{key}。", missing=[key])
        return None
    val = args[key]
    if not isinstance(val, str):
        raise Error("INVALID_INPUT", f"参数 {key} 必须是字符串。")
    if "\0" in val:
        raise Error("INVALID_INPUT", f"参数 {key} 包含非法空字符。")
    if not allow_empty and not val.strip():
        raise Error("INVALID_INPUT", f"参数 {key} 不能为空字符串。")
    if len(val) > max_len:
        raise Error("INVALID_INPUT", f"参数 {key} 超出长度限制（上限 {max_len}）。")
    return val if allow_empty else val.strip()


def _cli_token(args, key, *, required=False, max_len=256):
    val = _str_arg(args, key, required=required, allow_empty=False, max_len=max_len)
    if val is not None and val.startswith("-"):
        raise Error("INVALID_INPUT", f"参数 {key} 不允许以 '-' 开头。")
    return val


def _int_arg(args, key, *, required=False, minimum=1, maximum=1000000):
    if key not in args or args[key] is None:
        if required:
            raise Error("INVALID_INPUT", f"缺少必填参数：{key}。", missing=[key])
        return None
    val = args[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise Error("INVALID_INPUT", f"参数 {key} 必须是整数。")
    if val < minimum or val > maximum:
        raise Error("INVALID_INPUT", f"参数 {key} 超出范围（{minimum}..{maximum}）。")
    return val


def _bool_arg(args, key, *, default=False):
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise Error("INVALID_INPUT", f"参数 {key} 必须是布尔值。")
    return val


def _str_list_arg(args, key, *, required=False, max_items=50, no_dash=True):
    if key not in args or args[key] is None:
        if required:
            raise Error("INVALID_INPUT", f"缺少必填参数：{key}。", missing=[key])
        return []
    val = args[key]
    if not isinstance(val, list) or len(val) > max_items:
        raise Error("INVALID_INPUT", f"参数 {key} 必须是长度不超过 {max_items} 的字符串数组。")
    out = []
    for item in val:
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise Error("INVALID_INPUT", f"参数 {key} 包含非法字符串项。")
        s = item.strip()
        if no_dash and s.startswith("-"):
            raise Error("INVALID_INPUT", f"参数 {key} 项不允许以 '-' 开头。")
        out.append(s)
    if required and not out:
        raise Error("INVALID_INPUT", f"必填数组参数 {key} 不能为空。", missing=[key])
    return out


def _infer_kind_from_id(uid):
    for prefix, kind in ID_PREFIX_TO_KIND.items():
        if uid.startswith(prefix):
            return kind
    return None


def _extract_rev_from_cmd(cmd_text):
    if not isinstance(cmd_text, str):
        return None
    m = re.search(r"--rev\s+(\d+)\b", cmd_text)
    return int(m.group(1)) if m else None


def _mcp_hint_for_action(action_name, *, work_name, task_id, rev, review_digest=None, target=None, plan_rev=None):
    if action_name == "pin_artifacts":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "advance", "task_id": task_id, "rev": rev, "artifacts": ["<relative-or-alias-path>"]},
        }
    if action_name == "set_conclusion":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "advance", "task_id": task_id, "rev": rev, "conclusion": "<结论摘要>"},
        }
    if action_name == "set_acceptance":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "advance", "task_id": task_id, "rev": rev, "acceptance": "<明确验收条件>"},
        }
    if action_name == "confirm_plan":
        plan_id = target if isinstance(target, str) and target.startswith("PLAN-") else "<PLAN-ID>"
        rev_val = plan_rev if isinstance(plan_rev, int) and plan_rev > 0 else "<PLAN-REV>"
        return {
            "mcp_tool": "workhub_record_write",
            "mcp_args": {"work": work_name, "kind": "plan", "action": "confirm", "id": plan_id, "rev": rev_val},
        }
    if action_name in ("bind_case", "bind_production_window_case"):
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "link", "task_id": task_id, "rev": rev, "links": ["<CASE-ID@V>"]},
        }
    if action_name == "record_verify":
        return {
            "mcp_tool": "workhub_record_write",
            "mcp_args": {"work": work_name, "kind": "verify", "action": "record", "id": task_id, "cases": ["<CASE-ID@V>"], "samples": {"<CASE-ID@V>": {"status": "pass"}}},
        }
    if action_name == "task_signoff":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "signoff", "task_id": task_id, "rev": rev, "digest": review_digest or "<review_digest>"},
        }
    if action_name == "clear_blocker":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "advance", "task_id": task_id, "rev": rev, "blocker": ""},
        }
    if action_name == "check_upstream_task":
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "check", "task_id": target or "<UPSTREAM-TASK-ID>"},
        }
    if action_name in ("unlink_cancelled_dependency", "unlink_missing_dependency"):
        return {
            "mcp_tool": "workhub_task_action",
            "mcp_args": {"work": work_name, "action": "link", "task_id": task_id, "rev": rev, "remove_depends_on": [target or "<UPSTREAM-TASK-ID>"]},
        }
    return mcp_coding.coding_check_hint(action_name, work_name=work_name, task_id=task_id, rev=rev)


def _project_check_for_mcp(result, *, work_name, task_id):
    if not isinstance(result, dict):
        return result
    out = dict(result)
    rev = out.get("rev", 1)
    rdig = out.get("review_digest")
    code_to_action = {
        "missing_artifact": "pin_artifacts",
        "artifact_changed": "pin_artifacts",
        "missing_conclusion": "set_conclusion",
        "missing_acceptance": "set_acceptance",
        "missing_confirmed_plan": "confirm_plan",
        "plan_unconfirmed": "confirm_plan",
        "missing_cases": "bind_case",
        "missing_cross_repo_case": "bind_case",
        "missing_evidence": "record_verify",
        "needs_confirmation": "task_signoff",
        "invalid_signoff": "task_signoff",
        "blocked": "clear_blocker",
        "missing_gate": "gate_run",
        "stale_gate": "gate_run",
        "failed_gate": "gate_run",
        "pending_gate": "gate_run",
        "missing_code_review": "code_review",
        "blocked_code_review": "code_review",
        "invalid_code_review": "code_review",
        "missing_deployment": "pin_deployment",
        "not_observing_production": "pin_deployment",
        "upstream_pending": "check_upstream_task",
        "upstream_cancelled": "unlink_cancelled_dependency",
        "missing_dependency": "unlink_missing_dependency",
    }
    if isinstance(out.get("next_actions"), list):
        mapped = []
        for item in out["next_actions"]:
            if not isinstance(item, dict):
                mapped.append(item)
                continue
            entry = dict(item)
            hint = _mcp_hint_for_action(entry.get("action"), work_name=work_name, task_id=task_id,
                                        rev=rev, review_digest=rdig, target=entry.get("target"),
                                        plan_rev=_extract_rev_from_cmd(entry.get("cmd")))
            if hint:
                entry.update(hint)
                entry.pop("cmd", None)
            mapped.append(entry)
        out["next_actions"] = mapped
    if isinstance(out.get("diagnostics"), list):
        diags = []
        for item in out["diagnostics"]:
            if not isinstance(item, dict):
                diags.append(item)
                continue
            entry = dict(item)
            act = code_to_action.get(entry.get("code"))
            if entry.get("code") == "missing_candidate" and "artifact_digest" in (out.get("requirements") or ()):
                act = "pin_artifacts"
            hint = _mcp_hint_for_action(act, work_name=work_name, task_id=task_id, rev=rev,
                                        review_digest=rdig, target=entry.get("target"),
                                        plan_rev=_extract_rev_from_cmd(entry.get("next_action")))
            if hint:
                entry.update(hint)
                entry["next_action"] = f"调用 {hint['mcp_tool']}({json.dumps(hint['mcp_args'], ensure_ascii=False)})"
            diags.append(entry)
        out["diagnostics"] = diags
    return out


def _sanitize_context_payload(payload, *, profile):
    """剥离 WorkHub 内部存储路径，将提示语改写为透明 MCP 契约，保留获授权的业务资源路径。"""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    out["execution_mode"] = "mcp"
    out["profile"] = profile
    out["core_rules"] = CORE_RULES_DISTILLED
    for key in ("personal_rules", "pack_rules", "work_rules"):
        rule = out.get(key)
        if isinstance(rule, dict):
            cleaned = {k: v for k, v in rule.items() if k != "path"}
            out[key] = cleaned
    if isinstance(out.get("skills"), list):
        cleaned_skills = []
        for item in out["skills"]:
            if not isinstance(item, dict):
                continue
            entry = {k: v for k, v in item.items() if k != "path"}
            cleaned_skills.append(entry)
        out["skills"] = cleaned_skills
    if "history_search_hint" in out:
        out["history_search_hint"] = "使用 workhub_read(target='search', work=..., query=...) 检索历史记录"
    if isinstance(out.get("related"), list):
        rel_out = []
        for item in out["related"]:
            if not isinstance(item, dict):
                rel_out.append(item)
                continue
            entry = dict(item)
            if "read_hint" in entry:
                kind = entry.get("kind")
                uid = entry.get("id")
                ver = entry.get("version")
                if kind == "plan":
                    entry["read_hint"] = (
                        f"使用 workhub_read(target='record', kind='plan', ids=['{uid}'], view='review'"
                        + (f", version={ver}" if isinstance(ver, int) and ver > 0 else "")
                        + ")"
                    )
                elif kind in ("case", "suite"):
                    entry["read_hint"] = (
                        f"使用 workhub_read(target='record', kind='{kind}', ids=['{uid}']"
                        + (f", version={ver}" if isinstance(ver, int) and ver > 0 else "")
                        + ")"
                    )
            rel_out.append(entry)
        out["related"] = rel_out
    return out


def _clean_subprocess_env(root_path):
    env = {k: os.environ[k] for k in _ENV_KEEP_KEYS if k in os.environ}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # 明确清理外部可能残留的 WF_* 变量，避免意外影响目标 Work 或 Task
    for k in list(env):
        if k.startswith("WF_"):
            env.pop(k, None)
    env["WF_HOME_ROOT"] = str(root_path)
    return env


def _safe_under_dir(base_dir, rel_str):
    base = Path(base_dir).resolve()
    require(not base.is_symlink() and base.is_dir(), "目标目录不可用。", "UNSAFE_PATH")
    rel_posix = PurePosixPath(rel_str)
    require(
        not rel_posix.is_absolute()
        and bool(rel_posix.parts)
        and all(p not in ("", ".", "..") for p in rel_posix.parts),
        "禁止路径穿越或绝对路径。",
        "UNSAFE_PATH",
    )
    cur = base
    for part in rel_posix.parts:
        cur = cur / part
        require(not cur.is_symlink(), "禁止访问软链接。", "UNSAFE_PATH")
    resolved = cur.resolve()
    require(resolved.is_relative_to(base), "路径越界。", "UNSAFE_PATH")
    require(resolved.is_file(), "目标文件不存在。", "NOT_FOUND")
    require(resolved.stat().st_nlink == 1, "拒绝多重硬链接。", "UNSAFE_PATH")
    return resolved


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


def _supports_guard_in_scope(root, guard_name, pack_filter=None):
    if pack_filter:
        return _pack_has_guard(root, pack_filter, guard_name)
    packs_dir = Path(root) / "packs"
    if not packs_dir.is_dir() or packs_dir.is_symlink():
        return False
    for entry in packs_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."):
            if _pack_has_guard(root, entry.name, guard_name):
                return True
    return False


class HomeWorkflowService:
    """无传输层耦合的 WorkHub MCP 服务核心。"""

    def __init__(self, *, root=None, profile="default", default_work=None, pack_filter=None):
        if profile not in ("default", "review"):
            raise ValueError(f"Unsupported profile: {profile}")
        self.root = Path(DEFAULT_ROOT if root is None else root).resolve()
        self.profile = profile
        self.default_work = default_work
        self.pack_filter = pack_filter
        self.wf_bin = self.root / "wf"
        self.jobs = GateJobManager()
        self.coding_enabled = mcp_coding.supports_coding_tools(
            self.root, self.pack_filter, pack_has_guard_fn=_pack_has_guard,
        )
        self.artifact_enabled = _supports_guard_in_scope(self.root, "artifact_digest", self.pack_filter)
        registry.ensure_extensions()

    def _log_event(self, tool_name, arguments, response, duration_ms):
        """写入脱敏 MCP 调用审计日志到 <root>/.local/mcp/events.jsonl（不记录正文 body 或凭证）。"""
        if os.environ.get("WF_MCP_LOG", "1") == "0":
            return
        try:
            args = arguments if isinstance(arguments, dict) else {}
            err = response.get("error") if isinstance(response, dict) else None
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "pid": os.getpid(),
                "profile": self.profile,
                "pack_filter": self.pack_filter,
                "tool": tool_name,
                "work": response.get("work") if isinstance(response, dict) else args.get("work"),
                "arg_keys": sorted(str(k) for k in args.keys()),
                "ok": bool(response.get("ok")) if isinstance(response, dict) else False,
                "duration_ms": int(duration_ms),
            }
            for meta_key in ("target", "kind", "action", "skill_name", "view", "task", "task_id"):
                val = args.get(meta_key)
                if isinstance(val, str) and val and len(val) <= 128:
                    entry[meta_key] = val
            if isinstance(err, dict):
                entry["error_code"] = err.get("code")
                msg = err.get("message")
                if isinstance(msg, str) and msg:
                    entry["error_msg"] = msg[:200]
            log_dir = self.root / ".local" / "mcp"
            if (self.root / ".local").is_symlink() or log_dir.is_symlink():
                return
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "events.jsonl"
            if log_file.is_symlink():
                return
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def _output_dirs(self, ws, work_name):
        work = ws.works[work_name]
        active_dirs = [
            {
                "alias": r["alias"],
                "path": r["path"],
                "source": "resource",
                "artifact_example": f"{r['alias']}:ready/<slug>/article.md",
            }
            for r in ws.resources(work)
            if r.get("kind") == "dir" and r.get("mode") == "active"
        ]
        if active_dirs:
            return active_dirs
        pack_name = work.get("pack") or "coding"
        if _pack_has_guard(self.root, pack_name, "artifact_digest"):
            return [{
                "alias": None,
                "path": str((self.root / "work" / work_name).resolve()),
                "source": "work_internal",
                "artifact_example": "ready/<slug>/article.md",
                "note": "当前 Work 尚未挂载独立外置目录，暂落盘至该工作空间目录（drafts/<slug>/ 与 ready/<slug>/）。",
            }]
        return []

    def _available_packs(self):
        packs_dir = self.root / "packs"
        out = []
        if not packs_dir.is_dir() or packs_dir.is_symlink():
            return out
        for entry in sorted(packs_dir.iterdir()):
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            wf_file = entry / "workflow.json"
            if wf_file.is_symlink() or not wf_file.is_file():
                continue
            if self.pack_filter and entry.name != self.pack_filter:
                continue
            try:
                cfg = json.loads(wf_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            default_type = cfg.get("default_task_type")
            raw_task_types = cfg.get("task_types") or {}
            task_types = sorted(raw_task_types.keys()) if isinstance(raw_task_types, dict) else []
            default_type_cfg = raw_task_types.get(default_type) if isinstance(raw_task_types, dict) else None
            requires_resource = (
                default_type_cfg["requires_resource"]
                if isinstance(default_type_cfg, dict) and isinstance(default_type_cfg.get("requires_resource"), bool)
                else True
            )
            raw_desc = cfg.get("description")
            description = raw_desc.strip() if isinstance(raw_desc, str) else ""
            out.append({
                "name": entry.name,
                "description": description,
                "default_task_type": default_type,
                "task_types": task_types,
                "requires_resource": requires_resource,
            })
        return out

    def _work_visible(self, work_obj):
        if not self.pack_filter:
            return True
        return (work_obj.get("pack") or "coding") == self.pack_filter

    def _workspace(self):
        # 仅在构造 Workspace 快照期间临时切换 ROOT，构造完成后立即恢复，避免污染持久化测试进程池
        from . import core, workspace as ws_mod
        orig_core_root = core.ROOT
        orig_ws_root = ws_mod.ROOT
        if orig_core_root.resolve() == self.root and orig_ws_root.resolve() == self.root:
            return Workspace()
        try:
            core.ROOT = self.root
            ws_mod.ROOT = self.root
            return Workspace()
        finally:
            core.ROOT = orig_core_root
            ws_mod.ROOT = orig_ws_root

    def _build_wf_command(self, argv):
        require(self.wf_bin.is_file(), "WorkHub 入口脚本不可用。", "UNAVAILABLE")
        return [sys.executable, "-B", str(self.wf_bin), *argv], _clean_subprocess_env(self.root)

    def _run_wf(self, argv, *, stdin_obj=None):
        cmd, env = self._build_wf_command(argv)
        stdin_bytes = None
        if stdin_obj is not None:
            stdin_bytes = json.dumps(stdin_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_bytes,
                capture_output=True,
                cwd=str(self.root),
                env=env,
                timeout=CLI_TIMEOUT_SECONDS,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            raise Error("TIMEOUT", f"工作流命令执行超时（>{CLI_TIMEOUT_SECONDS}s）。")
        raw_out = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if not raw_out:
            raw_err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise Error("UNAVAILABLE", f"工作流引擎无响应输出（exit={proc.returncode}）。",
                        stderr_tail=raw_err[-400:] if raw_err else "")
        last_line = raw_out.splitlines()[-1]
        try:
            envelope = json.loads(last_line)
        except json.JSONDecodeError:
            raise Error("INVALID_DATA", "工作流引擎返回了非标准 JSON 输出。", exit_code=proc.returncode)
        if not isinstance(envelope, dict) or "ok" not in envelope:
            raise Error("INVALID_DATA", "工作流引擎返回信封结构无效。")
        return envelope

    def _match_cwd(self, ws, cwd_str):
        raw_p = Path(cwd_str)
        require(raw_p.is_absolute(), "cwd 必须是绝对路径。")
        require(raw_p.exists(), f"目录不存在：{cwd_str}。", "NOT_FOUND")
        resolved = raw_p.resolve()
        matched = []
        for wname, work in sorted(ws.works.items()):
            if not self._work_visible(work):
                continue
            if ws._matches_cwd(work, resolved):
                matched.append(work)
        active = [w for w in matched if w["status"] == "active"]
        return active if active else matched

    def _visible_active_names(self, ws):
        return sorted(k for k, v in ws.works.items() if v["status"] == "active" and self._work_visible(v))

    def _resolve_target_work(self, ws, *, work=None, cwd=None, allow_default=True):
        explicit = work
        if explicit:
            if explicit not in ws.works:
                raise Error("NOT_FOUND", f"找不到 Work：{explicit}。",
                            candidates=self._visible_active_names(ws))
            if not self._work_visible(ws.works[explicit]):
                raise Error(
                    "FORBIDDEN",
                    f"当前服务限定 pack='{self.pack_filter}'，禁止访问其他 Pack 的 Work：{explicit}。",
                    candidates=self._visible_active_names(ws),
                )
            return explicit
        if cwd:
            hits = self._match_cwd(ws, cwd)
            if len(hits) == 1:
                return hits[0]["name"]
            if len(hits) > 1:
                raise Error(
                    "AMBIGUOUS",
                    "当前目录匹配多个 Work，请显式指定 work 参数。",
                    candidates=[w["name"] for w in hits],
                )
            if allow_default and self.default_work and self.default_work in ws.works and self._work_visible(ws.works[self.default_work]):
                return self.default_work
            raise Error(
                "NOT_REGISTERED",
                "当前目录未绑定任何 WorkHub Work；若要操作已有 Work 请显式传 work，或调用 workhub_init 初始化新工作空间。",
                candidates=self._visible_active_names(ws),
            )
        if allow_default and self.default_work:
            if self.default_work not in ws.works:
                raise Error("NOT_FOUND", f"默认 Work 不存在：{self.default_work}。")
            if not self._work_visible(ws.works[self.default_work]):
                raise Error("FORBIDDEN", f"默认 Work（{self.default_work}）不属于限定 pack='{self.pack_filter}'。")
            return self.default_work
        raise Error(
            "INVALID_INPUT",
            "缺少目标工作空间定位：请提供 work 或 cwd（或调用 workhub_init 新建，或在启动时配置 --default-work）。",
            candidates=self._visible_active_names(ws),
        )

    def _skill_catalog(self, ws, work_name):
        work = ws.works[work_name]
        items = packs.discover_work_skills(work, root=self.root)
        return {item["name"]: item for item in items}

    def _lookup_record_kinds(self, ws, work_name, uids):
        """通过当前 Work 的受管 SQLite 索引按精确 ID 反查唯一 kind。"""
        if not uids:
            return {}
        from . import core, store as store_mod
        work = ws.works[work_name]
        repos = ws.repos(work)
        warnings = []
        orig_core_root = core.ROOT
        orig_store_root = store_mod.ROOT
        same_root = orig_core_root.resolve() == self.root and orig_store_root.resolve() == self.root
        try:
            if not same_root:
                core.ROOT = self.root
                store_mod.ROOT = self.root
            with store_mod.opened(work, repos, warnings, read_only=True) as st:
                found = {}
                for uid in uids:
                    rows = st.db.execute("SELECT DISTINCT kind FROM docs WHERE id=?", (uid,)).fetchall()
                    kinds = sorted({r[0] for r in rows if r and isinstance(r[0], str) and r[0] in RECORD_KINDS_ALL})
                    if len(kinds) == 1:
                        found[uid] = kinds[0]
                    elif len(kinds) > 1:
                        found[uid] = "AMBIGUOUS"
                return found
        except Error:
            return {}
        finally:
            if not same_root:
                core.ROOT = orig_core_root
                store_mod.ROOT = orig_store_root

    def _allowed_review_skills(self, ws, work_name, task_id):
        """计算独立盲审会话允许读取的技能集合（固定盲审技能 + Pack 级 review 技能 + 任务显式声明的 work 级风格技能）。"""
        allowed = set()
        for ext in registry.cli_extensions():
            allowed.update(ext.get("review_skill_names") or ())
        work = ws.works[work_name]
        pack_name = work.get("pack") or "coding"
        catalog = self._skill_catalog(ws, work_name)
        pack_review_skill = f"{pack_name}-review"
        if pack_review_skill in catalog:
            allowed.add(pack_review_skill)
        if _pack_has_guard(self.root, pack_name, "artifact_digest") and task_id:
            env = self._run_wf(["--work", work_name, "context", "--task", task_id, "--view", "review"])
            if env.get("ok") and isinstance(env.get("result"), dict):
                body = env["result"].get("body") or ""
                work_skills = {k for k, v in catalog.items() if v.get("scope") == "work"}
                for wskill in work_skills:
                    if re.search(rf"(?<![a-z0-9-]){re.escape(wskill)}(?![a-z0-9-])", body):
                        allowed.add(wskill)
        return allowed

    # ---- Tool Handlers ----

    def handle_resolve(self, args):
        _check_keys(args, {"cwd", "include_archived"})
        cwd = _str_arg(args, "cwd", max_len=1024)
        include_archived = _bool_arg(args, "include_archived", default=False)
        ws = self._workspace()
        works_out = []
        for wname, w in sorted(ws.works.items()):
            if not self._work_visible(w):
                continue
            if not include_archived and w["status"] != "active":
                continue
            res_list = []
            for r in ws.resources(w):
                res_list.append({
                    k: r[k] for k in ("alias", "name", "kind", "mode", "path", "defaultBranch") if k in r
                })
            works_out.append({
                "name": wname,
                "pack": w.get("pack") or "coding",
                "status": w["status"],
                "no_repo": len(res_list) == 0,
                "resources": res_list,
            })
        matched = []
        resolution = "listed"
        if cwd:
            hits = self._match_cwd(ws, cwd)
            matched = [w["name"] for w in hits]
            if len(matched) == 1:
                resolution = "matched"
            elif len(matched) > 1:
                resolution = "ambiguous"
            else:
                resolution = "not_registered"
        return _ok({
            "resolution": resolution,
            "pack_filter": self.pack_filter,
            "default_work": self.default_work,
            "matched_works": matched,
            "works": works_out,
            "available_packs": self._available_packs(),
        }, work=matched[0] if len(matched) == 1 else self.default_work)

    def handle_init(self, args):
        if self.profile == "review":
            raise Error("FORBIDDEN", "review profile 禁止初始化 Work。")
        req_fields = ("work",) if self.pack_filter else ("work", "pack")
        _check_keys(
            args,
            {"work", "pack", "workspace_dir", "no_repo", "dir_paths", "ref_dir_paths", "repo_paths", "ref_paths", "dry_run"},
            required=req_fields,
        )
        work_name = _cli_token(args, "work", required=True, max_len=64)
        pack_name = _cli_token(args, "pack") or self.pack_filter
        if not pack_name:
            raise Error("INVALID_INPUT", "缺少必填参数：pack。", missing=["pack"])
        if self.pack_filter and pack_name != self.pack_filter:
            raise Error("FORBIDDEN", f"当前服务限定 pack='{self.pack_filter}'，禁止初始化其他 Pack（{pack_name}）。")
        avail = {p["name"] for p in self._available_packs()}
        if pack_name not in avail:
            raise Error("INVALID_INPUT", f"不支持的 Pack：{pack_name}。", available_packs=sorted(avail))
        workspace_dir = _str_arg(args, "workspace_dir", max_len=1024)
        if workspace_dir is not None:
            require(Path(workspace_dir).is_absolute(), "workspace_dir 必须是本地绝对路径。")
        no_repo = _bool_arg(args, "no_repo", default=False)
        dir_paths = _str_list_arg(args, "dir_paths")
        if workspace_dir is not None:
            dir_paths = [f"workspace={workspace_dir}", *dir_paths]
        ref_dir_paths = _str_list_arg(args, "ref_dir_paths")
        repo_paths = _str_list_arg(args, "repo_paths")
        ref_paths = _str_list_arg(args, "ref_paths")
        dry_run = _bool_arg(args, "dry_run", default=False)
        if not no_repo and not any((dir_paths, ref_dir_paths, repo_paths, ref_paths)):
            if _pack_has_guard(self.root, pack_name, "artifact_digest"):
                raise Error(
                    "INVALID_INPUT",
                    f"初始化 {pack_name} Work 必须指定本地文件落盘位置（传 workspace_dir 或 dir_paths；若确认纯无目录模式请显式设 no_repo=true）。",
                    missing=["workspace_dir"],
                )
            raise Error("INVALID_INPUT", f"初始化 {pack_name} Work 需指定 repo_paths/ref_paths，或显式设 no_repo=true。")
        argv = ["init", work_name, "--pack", pack_name]
        if no_repo:
            argv.append("--no-repo")
        for p in dir_paths:
            argv.extend(["--dir-path", p])
        for p in ref_dir_paths:
            argv.extend(["--ref-dir-path", p])
        for p in repo_paths:
            argv.extend(["--repo-path", p])
        for p in ref_paths:
            argv.extend(["--ref-path", p])
        if dry_run:
            argv.append("--dry-run")
        return self._run_wf(argv)

    def handle_context(self, args):
        if self.profile == "review":
            _check_keys(args, {"work", "cwd", "task", "view", "trees"}, required=("task",))
            view = _str_arg(args, "view") or "review"
            if view != "review":
                raise Error("FORBIDDEN", "review profile 仅允许 view='review'。")
            resource = None
            topic = None
            limit = None
        else:
            _check_keys(args, {"work", "cwd", "task", "resource", "topic", "view", "limit", "trees"})
            view = _str_arg(args, "view") or "default"
            if view not in ("default", "review"):
                raise Error("INVALID_INPUT", "view 仅允许 default 或 review。")
            resource = _cli_token(args, "resource")
            topic = _str_arg(args, "topic")
            limit = _int_arg(args, "limit", minimum=1, maximum=20)
        work_arg = _cli_token(args, "work")
        cwd_arg = _str_arg(args, "cwd", max_len=1024)
        task_arg = _cli_token(args, "task")
        trees = _str_list_arg(args, "trees", max_items=10)
        if view == "review" and not task_arg:
            raise Error("INVALID_INPUT", "view='review' 时必须提供 task 参数。", missing=["task"])

        ws = self._workspace()
        target_work = self._resolve_target_work(ws, work=work_arg, cwd=cwd_arg)
        argv = ["--work", target_work, "context", "--view", view]
        if task_arg:
            argv.extend(["--task", task_arg])
        if resource:
            argv.extend(["--resource", resource])
        if topic:
            argv.extend(["--topic", topic])
        if limit is not None:
            argv.extend(["--limit", str(limit)])
        for tree in trees:
            argv.extend(["--tree", tree])
        env = self._run_wf(argv)
        if not env.get("ok"):
            return env
        sanitized = _sanitize_context_payload(env["result"], profile=self.profile)
        if view != "review":
            out_dirs = self._output_dirs(ws, target_work)
            if out_dirs:
                sanitized["output_dirs"] = out_dirs
        env["result"] = sanitized
        return env

    def handle_read(self, args):
        if not isinstance(args, dict):
            raise Error("INVALID_INPUT", "参数必须是 JSON 对象。")
        if self.profile == "review":
            target = _str_arg(args, "target", required=True)
            if target not in ("record", "skill"):
                raise Error("FORBIDDEN", "review profile 仅允许 target='record' 或 'skill'。")
            _check_keys(args, {"target", "work", "cwd", "kind", "ids", "version", "section", "outline", "view",
                               "skill_name", "file", "task"}, required=("target",))
        else:
            _check_keys(args, {"target", "work", "cwd", "kind", "ids", "version", "section", "outline", "view",
                               "skill_name", "file", "query", "resource", "status", "ready", "limit", "offset",
                               "stale_days", "all", "recent", "expand", "task", "task_id", "format",
                               "env_key", "topic", "local", "strict", "retro_action", "days"}, required=("target",))
            target = _str_arg(args, "target", required=True)
            if target not in ("record", "skill", "dashboard", "search", "summary", "env", "status", "doctor", "retro"):
                raise Error("INVALID_INPUT", "target 仅允许 record、skill、dashboard、search、summary、env、status、doctor 或 retro。")

        ws = self._workspace()
        work_arg = _cli_token(args, "work")
        cwd_arg = _str_arg(args, "cwd", max_len=1024)
        target_work = self._resolve_target_work(ws, work=work_arg, cwd=cwd_arg)

        if target == "dashboard":
            stale_days = _int_arg(args, "stale_days", minimum=1, maximum=365)
            argv = ["--work", target_work, "dashboard"]
            if stale_days is not None:
                argv.extend(["--stale-days", str(stale_days)])
            return self._run_wf(argv)

        if target == "summary":
            tid = _cli_token(args, "task_id") or _cli_token(args, "task")
            if not tid:
                raise Error("INVALID_INPUT", "target='summary' 必须提供 task_id 参数。", missing=["task_id"])
            fmt = _str_arg(args, "format") or "markdown"
            if fmt not in ("markdown", "json"):
                raise Error("INVALID_INPUT", "format 仅允许 markdown 或 json。")
            return self._run_wf(["--work", target_work, "task", "summary", tid, "--format", fmt])

        if target == "env":
            env_key = _cli_token(args, "env_key")
            if not env_key:
                return self._run_wf(["--work", target_work, "env", "list"])
            topic = _cli_token(args, "topic") or "logs"
            return self._run_wf(["--work", target_work, "env", "show", env_key, "--topic", topic])

        if target == "status":
            return self._run_wf(["--work", target_work, "status"])

        if target == "doctor":
            argv = ["--work", target_work, "doctor"]
            if _bool_arg(args, "local", default=True):
                argv.append("--local")
            if _bool_arg(args, "strict", default=False):
                argv.append("--strict")
            return self._run_wf(argv)

        if target == "retro":
            retro_act = _str_arg(args, "retro_action") or "stats"
            if retro_act not in ("stats", "pending"):
                raise Error("INVALID_INPUT", "只读 retro_action 仅允许 stats 或 pending。")
            argv = ["--work", target_work, "retro", retro_act]
            if retro_act == "stats":
                days = _int_arg(args, "days", minimum=1, maximum=365)
                if days is not None:
                    argv.extend(["--days", str(days)])
            if _bool_arg(args, "all", default=False):
                argv.append("--all")
            return self._run_wf(argv)

        if target == "search":
            query = _str_arg(args, "query")
            kind = _str_arg(args, "kind")
            resource = _cli_token(args, "resource")
            status = _cli_token(args, "status")
            ready = _bool_arg(args, "ready", default=False)
            limit = _int_arg(args, "limit", minimum=1, maximum=100)
            offset = _int_arg(args, "offset", minimum=0, maximum=10000)
            if ready:
                if kind is not None and kind != "task":
                    raise Error("INVALID_INPUT", "ready=true 仅支持 kind='task' 或省略 kind。")
                argv = ["--work", target_work, "task", "list", "--ready"]
                if query:
                    argv.extend(["--query", query])
                if resource:
                    argv.extend(["--resource", resource])
                if status:
                    argv.extend(["--status", status])
                if limit is not None:
                    argv.extend(["--limit", str(limit)])
                if offset is not None:
                    argv.extend(["--offset", str(offset)])
                return self._run_wf(argv)
            if not any((query, kind, resource, status)):
                raise Error("INVALID_INPUT", "search 至少需要提供 query、kind、resource、status 或 ready 之一。")
            if kind is not None and kind not in RECORD_KINDS_ALL:
                raise Error("INVALID_INPUT", f"不支持的记录类型：{kind}。")
            argv = ["--work", target_work, "search"]
            if query:
                argv.extend(["--query", query])
            if kind:
                argv.extend(["--kind", kind])
            if resource:
                argv.extend(["--resource", resource])
            if status:
                argv.extend(["--status", status])
            if limit is not None:
                argv.extend(["--limit", str(limit)])
            if offset is not None:
                argv.extend(["--offset", str(offset)])
            return self._run_wf(argv)

        if target == "record":
            kind = _str_arg(args, "kind")
            ids = _str_list_arg(args, "ids", required=True, max_items=20)
            version = _int_arg(args, "version", minimum=1, maximum=1000)
            section = _str_arg(args, "section")
            outline = _bool_arg(args, "outline", default=False)
            view = _str_arg(args, "view")

            def _read_one_kind(rec_kind, rec_ids):
                eff_view = view
                if self.profile == "review":
                    if rec_kind not in RECORD_KINDS_REVIEW:
                        raise Error("FORBIDDEN", f"review profile 禁止读取 {rec_kind} 记录（仅允许 plan/case/suite）。")
                    eff_view = "review"
                    if rec_kind in ("case", "suite"):
                        if version is None:
                            raise Error("FORBIDDEN", f"review profile 读取 {rec_kind} 时必须显式指定锁定 version。")
                        if len(rec_ids) > 1:
                            raise Error("FORBIDDEN", f"review profile 读取 {rec_kind} 时仅支持单条锁定版本读取。")
                elif rec_kind not in RECORD_KINDS_ALL:
                    raise Error("INVALID_INPUT", f"不支持的记录类型：{rec_kind}。")
                argv = ["--work", target_work, rec_kind, "show", *rec_ids]
                if version is not None and rec_kind in ("plan", "case", "suite"):
                    argv.extend(["--version", str(version)])
                if rec_kind == "plan":
                    if outline:
                        argv.append("--outline")
                    if section:
                        argv.extend(["--section", section])
                if rec_kind in ("plan", "case", "suite") and eff_view:
                    if eff_view not in ("default", "review"):
                        raise Error("INVALID_INPUT", f"{rec_kind} view 仅允许 default 或 review。")
                    argv.extend(["--view", eff_view])
                if rec_kind == "issue" and self.profile != "review":
                    if _bool_arg(args, "all", default=False):
                        argv.append("--all")
                    recent = _int_arg(args, "recent", minimum=1, maximum=500)
                    if recent is not None:
                        argv.extend(["--recent", str(recent)])
                if rec_kind == "suite" and _bool_arg(args, "expand", default=False):
                    argv.append("--expand")
                return self._run_wf(argv)

            if kind is not None:
                return _read_one_kind(kind, ids)

            # 未传 kind 时按 ID 前缀自动推断，未命中标准前缀时安全回退当前 Work 的 SQLite 索引反查精确 ID
            prefix_inferred = {uid: _infer_kind_from_id(uid) for uid in ids}
            unknown_ids = [uid for uid in ids if prefix_inferred[uid] is None]
            index_inferred = self._lookup_record_kinds(ws, target_work, unknown_ids) if unknown_ids else {}
            grouped = {}
            inferred_pairs = []
            for uid in ids:
                inferred = prefix_inferred[uid]
                if inferred is None:
                    looked_up = index_inferred.get(uid)
                    if looked_up == "AMBIGUOUS":
                        raise Error("INVALID_INPUT", f"ID 命中多个记录类型：{uid}，请显式传入 kind 参数。")
                    inferred = looked_up
                if inferred is None:
                    raise Error("INVALID_INPUT", f"无法从 ID 前缀或索引识别类型：{uid}，请显式传入 kind 参数（如 suite）。")
                if self.profile == "review" and inferred not in RECORD_KINDS_REVIEW:
                    raise Error("FORBIDDEN", f"review profile 禁止读取 {inferred} 记录（{uid}）。")
                grouped.setdefault(inferred, []).append(uid)
                inferred_pairs.append((inferred, uid))
            if len(grouped) == 1:
                only_kind, only_ids = next(iter(grouped.items()))
                return _read_one_kind(only_kind, only_ids)
            by_id = {}
            warnings = []
            for gkind, gids in grouped.items():
                env = _read_one_kind(gkind, gids)
                if not env.get("ok"):
                    return env
                warnings.extend(env.get("warnings") or ())
                res = env.get("result")
                if isinstance(res, dict) and isinstance(res.get("items"), list):
                    for item in res["items"]:
                        if isinstance(item, dict) and item.get("id"):
                            by_id[item["id"]] = item
                elif isinstance(res, dict) and res.get("id"):
                    by_id[res["id"]] = res
            ordered = [by_id[uid] for _, uid in inferred_pairs if uid in by_id]
            return _ok({"items": ordered, "count": len(ordered)}, work=target_work, warnings=warnings)

        # target == "skill"
        skill_name = _cli_token(args, "skill_name", required=True, max_len=128)
        companion_file = _str_arg(args, "file", max_len=256)
        task_arg = _cli_token(args, "task")
        catalog = self._skill_catalog(ws, target_work)
        if skill_name not in catalog:
            raise Error("NOT_FOUND", f"当前 Work（{target_work}）找不到技能：{skill_name}。",
                        available_skills=sorted(catalog))
        if self.profile == "review":
            allowed_skills = self._allowed_review_skills(ws, target_work, task_arg)
            if skill_name not in allowed_skills:
                raise Error("FORBIDDEN", f"review profile 不允许读取技能：{skill_name}。",
                            allowed_skills=sorted(allowed_skills))
        entry = catalog[skill_name]
        skill_md_path = _safe_under_dir(self.root, entry["path"])
        skill_dir = skill_md_path.parent
        if companion_file:
            target_file = _safe_under_dir(skill_dir, companion_file)
            if target_file.suffix.lower() not in ALLOWED_COMPANION_SUFFIXES:
                raise Error("FORBIDDEN", f"仅允许读取文本/参考文件（{', '.join(ALLOWED_COMPANION_SUFFIXES)}）。")
            rel_label = companion_file
        else:
            target_file = skill_md_path
            rel_label = "SKILL.md"
        raw = target_file.read_bytes()
        if len(raw) > MAX_READ_BYTES:
            raise Error("INVALID_DATA", f"技能文件体积超过上限（{MAX_READ_BYTES} bytes）。")
        content = raw.decode("utf-8")
        # 枚举目录内可读的附带参考文档（隐藏宿主机路径，仅返回相对文件名）
        companion_files = []
        for cur_dir, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            cur_p = Path(cur_dir)
            dirnames[:] = [d for d in sorted(dirnames) if not d.startswith(".") and not (cur_p / d).is_symlink()]
            for fn in sorted(filenames):
                fp = cur_p / fn
                if fp == skill_md_path or fp.is_symlink() or not fp.is_file():
                    continue
                if fp.suffix.lower() not in ALLOWED_COMPANION_SUFFIXES:
                    continue
                companion_files.append(fp.relative_to(skill_dir).as_posix())
        return _ok({
            "name": entry["name"],
            "scope": entry.get("scope"),
            "vendor": entry.get("vendor"),
            "file": rel_label,
            "content": content,
            "companion_files": companion_files[:30],
            "mcp_note": "技能中涉及 `./wf ...` 的操作请改用对应的 workhub_* MCP 工具执行，无需访问本地脚本。",
        }, work=target_work)

    def handle_record_write(self, args):
        if self.profile == "review":
            raise Error("FORBIDDEN", "review profile 禁止一切写操作。")
        _check_keys(
            args,
            {"work", "cwd", "kind", "action", "id", "rev", "title", "body", "section", "repos", "links",
             "depends_on", "task_type", "acceptance", "env", "candidate", "branch", "suites", "cases", "samples",
             "summary", "observation", "window", "reason", "key", "dry_run", "level", "risks", "prs", "priority",
             "fingerprint", "note", "status", "external_fix", "verifies", "rules", "tags", "suite_name", "plan_id",
             "tokens", "outcome", "mode", "resource_key", "dir_path"},
            required=("kind", "action"),
        )
        ws = self._workspace()
        target_work = self._resolve_target_work(ws, work=_cli_token(args, "work"),
                                                cwd=_str_arg(args, "cwd", max_len=1024))
        kind = _str_arg(args, "kind", required=True)
        action = _str_arg(args, "action", required=True)
        dry_run = _bool_arg(args, "dry_run", default=False)
        idem_key = _cli_token(args, "key", max_len=128)
        supports_idem = True

        argv = ["--work", target_work]
        stdin_obj = None

        if kind == "idea":
            if action == "create":
                title = _str_arg(args, "title", required=True)
                body = _str_arg(args, "body", allow_empty=True, max_len=100000)
                argv.extend(["idea", "create", "--title", title])
                for r in _str_list_arg(args, "repos"):
                    argv.extend(["--resource", r])
                for lnk in _str_list_arg(args, "links"):
                    argv.extend(["--link", lnk])
                if body is not None:
                    argv.extend(["--input", "-"])
                    stdin_obj = {"body": body}
            elif action == "archive":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                reason = _str_arg(args, "reason", required=True)
                argv.extend(["idea", "archive", uid, "--rev", str(rev), "--reason", reason])
            elif action == "promote":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                plan_id = _cli_token(args, "plan_id", required=True)
                argv.extend(["idea", "promote", uid, "--rev", str(rev), "--plan", plan_id])
            else:
                raise Error("INVALID_INPUT", "idea 仅支持 action='create'、'archive' 或 'promote'。")

        elif kind == "plan":
            if action == "create":
                title = _str_arg(args, "title", required=True)
                body = _str_arg(args, "body", required=True, max_len=100000)
                argv.extend(["plan", "create", "--title", title, "--input", "-"])
                for r in _str_list_arg(args, "repos"):
                    argv.extend(["--resource", r])
                for lnk in _str_list_arg(args, "links"):
                    argv.extend(["--link", lnk])
                stdin_obj = {"body": body}
            elif action == "revise":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                body = _str_arg(args, "body", required=True, max_len=100000)
                section = _str_arg(args, "section")
                argv.extend(["plan", "revise", uid, "--rev", str(rev), "--input", "-"])
                if section:
                    argv.extend(["--section", section])
                stdin_obj = {"body": body}
            elif action == "confirm":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                argv.extend(["plan", "confirm", uid, "--rev", str(rev)])
            elif action == "archive":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                reason = _str_arg(args, "reason", required=True)
                argv.extend(["plan", "archive", uid, "--rev", str(rev), "--reason", reason])
            else:
                raise Error("INVALID_INPUT", "plan 仅支持 action='create'、'revise'、'confirm' 或 'archive'。")

        elif kind == "task":
            if action != "create":
                raise Error("INVALID_INPUT", "task 写操作请在此工具使用 action='create'；状态流转请使用 workhub_task_action。")
            title = _str_arg(args, "title", required=True)
            body = _str_arg(args, "body", allow_empty=True, max_len=100000)
            task_type = _cli_token(args, "task_type")
            acceptance = _str_arg(args, "acceptance", max_len=2000)
            env_name = _cli_token(args, "env")
            candidate = _cli_token(args, "candidate")
            branch = _cli_token(args, "branch")
            level = _cli_token(args, "level")
            argv.extend(["task", "create", "--title", title])
            for r in _str_list_arg(args, "repos"):
                argv.extend(["--resource", r])
            for lnk in _str_list_arg(args, "links"):
                argv.extend(["--link", lnk])
            for dep in _str_list_arg(args, "depends_on"):
                argv.extend(["--depends-on", dep])
            for s in _str_list_arg(args, "suites"):
                argv.extend(["--suite", s])
            for risk in _str_list_arg(args, "risks"):
                argv.extend(["--risk", risk])
            for pr in _str_list_arg(args, "prs"):
                argv.extend(["--pr", pr])
            if task_type:
                argv.extend(["--type", task_type])
            if acceptance:
                argv.extend(["--acceptance", acceptance])
            if env_name:
                argv.extend(["--env", env_name])
            if candidate:
                argv.extend(["--candidate", candidate])
            if branch:
                argv.extend(["--branch", branch])
            if level:
                argv.extend(["--level", level])
            if body is not None:
                argv.extend(["--input", "-"])
                stdin_obj = {"body": body}

        elif kind == "issue":
            if action == "record":
                title = _str_arg(args, "title", required=True)
                body = _str_arg(args, "body", allow_empty=True, max_len=100000)
                argv.extend(["issue", "record", "--title", title])
                for r in _str_list_arg(args, "repos"):
                    argv.extend(["--resource", r])
                for lnk in _str_list_arg(args, "links"):
                    argv.extend(["--link", lnk])
                prio = _cli_token(args, "priority")
                if prio:
                    argv.extend(["--priority", prio])
                fp = _cli_token(args, "fingerprint")
                if fp:
                    argv.extend(["--fingerprint", fp])
                reason = _str_arg(args, "reason", max_len=1000)
                if reason:
                    argv.extend(["--reason", reason])
                if body is not None:
                    argv.extend(["--input", "-"])
                    stdin_obj = {"body": body}
            elif action == "observe":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                note = _str_arg(args, "note", required=True, max_len=2000)
                argv.extend(["issue", "observe", uid, "--rev", str(rev), "--note", note])
            elif action == "update":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                prio = _cli_token(args, "priority", required=True)
                reason = _str_arg(args, "reason", required=True, max_len=1000)
                argv.extend(["issue", "update", uid, "--rev", str(rev), "--priority", prio, "--reason", reason])
            elif action == "decide":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                status = _cli_token(args, "status", required=True)
                reason = _str_arg(args, "reason", required=True, max_len=1000)
                argv.extend(["issue", "decide", uid, "--rev", str(rev), "--status", status, "--reason", reason])
                ext_fix = _str_arg(args, "external_fix", max_len=512)
                if ext_fix:
                    argv.extend(["--external-fix", ext_fix])
                for v in _str_list_arg(args, "verifies"):
                    argv.extend(["--verify", v])
            else:
                raise Error("INVALID_INPUT", "issue 仅支持 record、observe、update 或 decide。")

        elif kind == "case":
            if action == "create":
                title = _str_arg(args, "title", required=True)
                body = _str_arg(args, "body", required=True, max_len=100000)
                rules = args.get("rules")
                if not isinstance(rules, dict) or not rules:
                    raise Error("INVALID_INPUT", "case create 必须提供非空对象 rules。", missing=["rules"])
                argv.extend(["case", "create", "--title", title, "--input", "-"])
                for r in _str_list_arg(args, "repos"):
                    argv.extend(["--resource", r])
                for lnk in _str_list_arg(args, "links"):
                    argv.extend(["--link", lnk])
                for tag in _str_list_arg(args, "tags"):
                    argv.extend(["--tag", tag])
                stdin_obj = {"body": body, "rules": rules}
            elif action == "revise":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                payload = {}
                if args.get("title") is not None:
                    payload["title"] = _str_arg(args, "title")
                if args.get("body") is not None:
                    payload["body"] = _str_arg(args, "body", allow_empty=True, max_len=100000)
                if args.get("rules") is not None:
                    if not isinstance(args["rules"], dict):
                        raise Error("INVALID_INPUT", "rules 必须是 JSON 对象。")
                    payload["rules"] = args["rules"]
                if not payload:
                    raise Error("INVALID_INPUT", "case revise 至少需要提供 title、body 或 rules 之一。")
                argv.extend(["case", "revise", uid, "--rev", str(rev), "--input", "-"])
                stdin_obj = payload
            elif action == "publish":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                argv.extend(["case", "publish", uid, "--rev", str(rev)])
            elif action == "retire":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                reason = _str_arg(args, "reason", required=True, max_len=1000)
                argv.extend(["case", "retire", uid, "--rev", str(rev), "--reason", reason])
            elif action == "suite":
                sname = _cli_token(args, "suite_name", required=True)
                cases = _str_list_arg(args, "cases", required=True)
                argv.extend(["case", "suite", sname])
                for c in cases:
                    argv.extend(["--case", c])
                rev = _int_arg(args, "rev")
                if rev is not None:
                    argv.extend(["--rev", str(rev)])
            else:
                raise Error("INVALID_INPUT", "case 仅支持 create、revise、publish、retire 或 suite。")

        elif kind == "feedback":
            if action == "record":
                title = _str_arg(args, "title", required=True)
                body = _str_arg(args, "body", allow_empty=True, max_len=100000)
                argv.extend(["feedback", "record", "--title", title])
                for r in _str_list_arg(args, "repos"):
                    argv.extend(["--resource", r])
                for lnk in _str_list_arg(args, "links"):
                    argv.extend(["--link", lnk])
                if body is not None:
                    argv.extend(["--input", "-"])
                    stdin_obj = {"body": body}
            elif action == "archive":
                uid = _cli_token(args, "id", required=True)
                rev = _int_arg(args, "rev", required=True)
                reason = _str_arg(args, "reason", required=True, max_len=1000)
                argv.extend(["feedback", "archive", uid, "--rev", str(rev), "--reason", reason])
            else:
                raise Error("INVALID_INPUT", "feedback 仅支持 record 或 archive。")

        elif kind == "verify":
            if action != "record":
                raise Error("INVALID_INPUT", "verify 仅支持 action='record'。")
            observation = _bool_arg(args, "observation", default=False)
            summary = _str_arg(args, "summary")
            env_name = _cli_token(args, "env", required=observation)
            candidate = _cli_token(args, "candidate", required=observation)
            window = args.get("window")
            if window is not None and not isinstance(window, dict):
                raise Error("INVALID_INPUT", "参数 window 必须是 JSON 对象。")
            if observation:
                if _cli_token(args, "id"):
                    raise Error("INVALID_INPUT", "verify record 开启 observation=true 时不允许传 id（无 Task 例行观测模式）。")
                cases = _str_list_arg(args, "cases")
                samples = args.get("samples")
                if samples is not None and not isinstance(samples, dict):
                    raise Error("INVALID_INPUT", "参数 samples 必须是 JSON 对象。")
                if not cases and not summary:
                    raise Error("INVALID_INPUT", "verify record(observation=true) 至少需要提供 summary 或 cases。", missing=["summary"])
                argv.extend(["verify", "record", "--observation", "--env", env_name, "--candidate", candidate, "--input", "-"])
                for c in cases:
                    argv.extend(["--case", c])
                stdin_obj = {}
                if samples:
                    stdin_obj["samples"] = samples
                if summary:
                    stdin_obj["summary"] = summary
                if window is not None:
                    stdin_obj["window"] = window
            else:
                task_id = _cli_token(args, "id", required=True)
                cases = _str_list_arg(args, "cases", required=True)
                samples = args.get("samples")
                if not isinstance(samples, dict) or not samples:
                    raise Error("INVALID_INPUT", "verify record 必须提供非空对象 samples。", missing=["samples"])
                argv.extend(["verify", "record", "--task", task_id, "--input", "-"])
                for c in cases:
                    argv.extend(["--case", c])
                if env_name:
                    argv.extend(["--env", env_name])
                if candidate:
                    argv.extend(["--candidate", candidate])
                stdin_obj = {"samples": samples}
                if summary:
                    stdin_obj["summary"] = summary
                if window is not None:
                    stdin_obj["window"] = window

        elif kind == "retro":
            supports_idem = False
            if action == "reviewed":
                tokens = _str_list_arg(args, "tokens", required=True)
                argv.extend(["retro", "reviewed", *tokens])
            elif action == "run-log":
                outcome = _cli_token(args, "outcome", required=True)
                reason = _cli_token(args, "reason", required=True)
                argv.extend(["retro", "run-log", "--outcome", outcome, "--reason", reason])
                tid = _cli_token(args, "id")
                if tid:
                    argv.extend(["--task", tid])
                mode = _cli_token(args, "mode")
                if mode:
                    argv.extend(["--mode", mode])
            else:
                raise Error("INVALID_INPUT", "retro 写操作仅支持 reviewed 或 run-log。")

        elif kind == "resource":
            if action == "register":
                supports_idem = False
                rkey = _cli_token(args, "resource_key", required=True)
                rev = _int_arg(args, "rev", required=True)
                argv.extend(["resource", "register", rkey, "--rev", str(rev)])
            elif action == "add":
                _check_keys(
                    args,
                    {"work", "cwd", "kind", "action", "dir_path", "mode", "rev", "key", "dry_run"},
                    required=("kind", "action", "dir_path", "mode", "rev"),
                )
                dir_path = _str_arg(args, "dir_path", required=True, max_len=1024)
                if dir_path.startswith("-"):
                    raise Error("INVALID_INPUT", "参数 dir_path 不允许以 '-' 开头。")
                res_mode = _str_arg(args, "mode", required=True, max_len=32)
                if res_mode not in ("reference", "active"):
                    raise Error("INVALID_INPUT", "resource add 的 mode 仅允许 'reference' 或 'active'。")
                rev = _int_arg(args, "rev", required=True)
                argv.extend(["resource", "add", "--dir-path", dir_path, "--mode", res_mode, "--rev", str(rev)])
            else:
                raise Error("INVALID_INPUT", "resource 写操作仅支持 register 或 add。")

        else:
            raise Error("INVALID_INPUT", "kind 仅支持 idea、plan、task、issue、case、feedback、verify、retro 或 resource。")

        if dry_run:
            argv.append("--dry-run")
        if idem_key and supports_idem:
            argv.extend(["--key", idem_key])
        return self._run_wf(argv, stdin_obj=stdin_obj)

    def handle_task_action(self, args):
        if self.profile == "review":
            raise Error("FORBIDDEN", "review profile 禁止任务操作。")
        _check_keys(
            args,
            {"work", "cwd", "action", "task_id", "rev", "stage", "title", "body", "decision",
             "acceptance", "conclusion", "blocker", "artifacts", "links", "depends_on", "remove_depends_on",
             "cases", "suites", "digest", "reason", "closeout", "key", "dry_run",
             "env", "candidate", "branch", "prs", "add_repos", "level", "risks",
             "review", "reviewer", "review_of", "resolve_review", "waive_review", "trees",
             "deployed_at", "deploy_version", "deploy_source", "deploy_note", "note"},
            required=("action", "task_id"),
        )
        ws = self._workspace()
        target_work = self._resolve_target_work(ws, work=_cli_token(args, "work"),
                                                cwd=_str_arg(args, "cwd", max_len=1024))
        action = _str_arg(args, "action", required=True)
        task_id = _cli_token(args, "task_id", required=True)
        dry_run = _bool_arg(args, "dry_run", default=False)
        idem_key = _cli_token(args, "key", max_len=128)

        argv = ["--work", target_work, "task"]
        if action == "check":
            argv.extend(["check", task_id])
            if _bool_arg(args, "closeout", default=False):
                argv.append("--closeout")
            env = self._run_wf(argv)
            if isinstance(env.get("result"), dict):
                env["result"] = _project_check_for_mcp(env["result"], work_name=target_work, task_id=task_id)
            return env

        rev = _int_arg(args, "rev", required=True)
        if action == "advance":
            argv.extend(["advance", task_id, "--rev", str(rev)])
            stage = _cli_token(args, "stage")
            if stage:
                argv.extend(["--stage", stage])
            title = _str_arg(args, "title")
            if title:
                argv.extend(["--title", title])
            if "body" in args and args["body"] is not None:
                body = _str_arg(args, "body", allow_empty=True, max_len=100000)
                argv.extend(["--body", body])
            for key in ("decision", "acceptance", "conclusion", "blocker", "reason", "deploy_note"):
                val = _str_arg(args, key, allow_empty=(key == "blocker"), max_len=2000)
                if val is not None:
                    argv.extend(["--" + key.replace("_", "-"), val])
            for key in ("env", "candidate", "branch", "level", "review", "reviewer", "review_of",
                        "resolve_review", "waive_review", "deployed_at", "deploy_version", "deploy_source"):
                val = _cli_token(args, key, max_len=256)
                if val is not None:
                    argv.extend(["--" + key.replace("_", "-"), val])
            for art in _str_list_arg(args, "artifacts", max_items=32):
                argv.extend(["--artifact", art])
            for c in _str_list_arg(args, "cases"):
                argv.extend(["--case", c])
            for s in _str_list_arg(args, "suites"):
                argv.extend(["--suite", s])
            for r in _str_list_arg(args, "add_repos"):
                argv.extend(["--add-repo", r])
            for pr in _str_list_arg(args, "prs"):
                argv.extend(["--pr", pr])
            for risk in _str_list_arg(args, "risks"):
                argv.extend(["--risk", risk])
            for tr in _str_list_arg(args, "trees", max_items=10):
                argv.extend(["--tree", tr])
        elif action == "deliver":
            argv.extend(["deliver", task_id, "--rev", str(rev)])
            for pr in _str_list_arg(args, "prs"):
                argv.extend(["--pr", pr])
            conclusion = _str_arg(args, "conclusion", max_len=2000)
            if conclusion:
                argv.extend(["--conclusion", conclusion])
            note = _str_arg(args, "note", max_len=2000)
            if note:
                argv.extend(["--note", note])
        elif action == "link":
            links = _str_list_arg(args, "links")
            suites = _str_list_arg(args, "suites")
            deps = _str_list_arg(args, "depends_on")
            rm_deps = _str_list_arg(args, "remove_depends_on")
            if not links and not suites and not deps and not rm_deps:
                raise Error("INVALID_INPUT", "link 操作至少需要提供 links、suites、depends_on 或 remove_depends_on 之一。")
            argv.extend(["link", task_id, "--rev", str(rev)])
            for lnk in links:
                argv.extend(["--link", lnk])
            for s in suites:
                argv.extend(["--suite", s])
            for dep in deps:
                argv.extend(["--depends-on", dep])
            for dep in rm_deps:
                argv.extend(["--remove-depends-on", dep])
        elif action == "signoff":
            digest = _cli_token(args, "digest", required=True, max_len=128)
            argv.extend(["signoff", task_id, "--rev", str(rev), "--digest", digest])
        elif action == "complete":
            argv.extend(["complete", task_id, "--rev", str(rev)])
            for pr in _str_list_arg(args, "prs"):
                argv.extend(["--pr", pr])
            conclusion = _str_arg(args, "conclusion", max_len=2000)
            if conclusion:
                argv.extend(["--conclusion", conclusion])
        elif action == "cancel":
            reason = _str_arg(args, "reason", required=True, max_len=1000)
            argv.extend(["cancel", task_id, "--rev", str(rev), "--reason", reason])
        else:
            raise Error("INVALID_INPUT", "action 仅支持 check、advance、deliver、link、signoff、complete 或 cancel。")

        if dry_run:
            argv.append("--dry-run")
        if idem_key and action != "signoff":
            argv.extend(["--key", idem_key])
        return self._run_wf(argv)

    def _coding_helpers(self):
        return {
            "check_keys": _check_keys,
            "str_arg": _str_arg,
            "cli_token": _cli_token,
            "bool_arg": _bool_arg,
            "ok": _ok,
        }

    def dispatch(self, tool_name, arguments):
        started = time.perf_counter()
        try:
            if tool_name == "workhub_resolve":
                resp = self.handle_resolve(arguments)
            elif tool_name == "workhub_init":
                resp = self.handle_init(arguments)
            elif tool_name == "workhub_context":
                resp = self.handle_context(arguments)
            elif tool_name == "workhub_read":
                resp = self.handle_read(arguments)
            elif tool_name == "workhub_record_write":
                resp = self.handle_record_write(arguments)
            elif tool_name == "workhub_task_action":
                resp = self.handle_task_action(arguments)
            elif tool_name == "workhub_worktree" and self.coding_enabled:
                resp = mcp_coding.handle_worktree(self, arguments, self._coding_helpers())
            elif tool_name == "workhub_gate" and self.coding_enabled:
                resp = mcp_coding.handle_gate(self, self.jobs, arguments, self._coding_helpers())
            else:
                resp = _err("UNKNOWN_TOOL", f"未知或未授权的工具：{tool_name}")
        except Error as exc:
            resp = _err(exc.code, str(exc), **exc.details)
        elapsed_ms = (time.perf_counter() - started) * 1000
        self._log_event(tool_name, arguments, resp, elapsed_ms)
        return resp

    def tool_specs(self):
        if self.profile == "review":
            return _review_tool_specs(
                default_work=self.default_work,
                pack_filter=self.pack_filter,
                coding_enabled=self.coding_enabled,
            )
        specs = _default_tool_specs(
            default_work=self.default_work,
            pack_filter=self.pack_filter,
            available_packs=self._available_packs(),
            coding_enabled=self.coding_enabled,
            artifact_enabled=self.artifact_enabled,
        )
        if self.coding_enabled:
            specs.extend(mcp_coding.coding_tool_specs(default_work=self.default_work))
        return specs


def _work_hint(default_work):
    if default_work:
        return f"目标 Work 短名（可省略，默认已绑定 '{default_work}'）。"
    return "目标 Work 短名（如 studio / acme）；未提供 cwd 时必填。"


def _default_tool_specs(*, default_work=None, pack_filter=None, available_packs=(),
                        coding_enabled=True, artifact_enabled=True):
    work_desc = _work_hint(default_work)
    write_req = ["kind", "action"] if default_work else ["work", "kind", "action"]
    task_act_req = ["action", "task_id"] if default_work else ["work", "action", "task_id"]
    init_req = ["work"] if pack_filter else ["work", "pack"]
    pack_items = []
    for p in available_packs:
        if isinstance(p, dict) and isinstance(p.get("name"), str):
            pack_items.append((p["name"], (p.get("description") or "").strip()))
        elif isinstance(p, str):
            pack_items.append((p, ""))
    pack_names = [name for name, _ in pack_items]
    pack_enum = [pack_filter] if pack_filter else (pack_names or ["coding", "media"])
    pack_summary = "；".join(
        f"{name}（{desc.rstrip('。')}）" if desc else name
        for name, desc in pack_items
    )
    if pack_filter:
        filtered_desc = next((desc.rstrip("。") for name, desc in pack_items if name == pack_filter and desc), "")
        pack_desc = (
            f"领域 Pack（当前服务已锁定为 '{pack_filter}'：{filtered_desc}，可省略）。"
            if filtered_desc else f"领域 Pack（当前服务已锁定为 '{pack_filter}'，可省略）。"
        )
    elif pack_summary:
        pack_desc = f"领域 Pack（必填）。可用领域包：{pack_summary}。"
    else:
        pack_desc = "领域 Pack（必填：如 general 通用轻量、coding 软件研发、media 纯图文创作）。"

    context_props = {
        "work": {"type": "string", "description": work_desc},
        "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一，未绑定 default_work 时必填其一）。"},
        "task": {"type": "string", "description": "可选：指定任务 ID（TASK-xxxxxxxxxxxx）。"},
        "resource": {"type": "string", "description": "可选：按资源别名过滤活跃参考索引。"},
        "topic": {"type": "string", "description": "可选：按关键词筛选活跃记录索引。"},
        "view": {"type": "string", "enum": ["default", "review"], "description": "视角：default（工作视角）或 review（独立盲审视角，需同时传 task）。"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "活跃参考索引返回上限（默认 5）。"},
    }
    if coding_enabled:
        context_props["trees"] = {"type": "array", "items": {"type": "string"}, "description": "coding 盲审绑定工作树快照（单仓 PATH 或跨仓 ALIAS=PATH）。"}

    read_targets = ["record", "skill", "dashboard", "search", "summary", "status", "doctor", "retro"]
    if coding_enabled:
        read_targets.append("env")
    read_props = {
        "target": {"type": "string", "enum": read_targets, "description": "读取目标类型（必填）。"},
        "work": {"type": "string", "description": work_desc},
        "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一）。"},
        "kind": {"type": "string", "enum": list(RECORD_KINDS_ALL), "description": "record 可选（不传时先按标准 ID 前缀识别，未命中时回退当前 Work 索引反查自定义 ID 如 EXT-*；仅命中多个类型时需显式传 kind）；search 可选记录类型过滤。"},
        "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20, "description": "record 必填：记录 ID 列表（支持混传多类型 ID 一次拉齐）。"},
        "version": {"type": "integer", "minimum": 1, "description": "plan/case/suite 可选冻结版本号。"},
        "section": {"type": "string", "description": "plan 可选：仅读指定二级标题章节。"},
        "outline": {"type": "boolean", "description": "plan 可选：仅读元信息与章节目录。"},
        "view": {"type": "string", "enum": ["default", "review"], "description": "plan 可选视角。"},
        "skill_name": {"type": "string", "description": "skill 必填：技能名（如 media-draft、style-xxx、wf-plan）。"},
        "file": {"type": "string", "description": "skill 可选：技能目录内相对参考文件路径（如 references/guide.md）。"},
        "query": {"type": "string", "description": "search 检索关键词。"},
        "resource": {"type": "string", "description": "search 可选资源别名过滤。"},
        "status": {"type": "string", "description": "search 可选状态过滤。"},
        "ready": {"type": "boolean", "description": "search 可选：仅列出可领单活跃任务（透传至 task list --ready，仅支持 task）。"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "offset": {"type": "integer", "minimum": 0},
        "stale_days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "dashboard 陈旧阈值天数。"},
        "all": {"type": "boolean", "description": "issue/retro 可选：返回全量记录或跨 Work 统计。"},
        "recent": {"type": "integer", "minimum": 1, "maximum": 500, "description": "issue 可选：最近 N 条观察记录。"},
        "expand": {"type": "boolean", "description": "suite 可选：展开套件内用例详情。"},
        "task": {"type": "string", "description": "可选任务上下文。"},
        "task_id": {"type": "string", "description": "summary 必填任务 ID。"},
        "format": {"type": "string", "enum": ["markdown", "json"], "description": "summary 输出格式（默认 markdown）。"},
        "local": {"type": "boolean", "description": "doctor 可选（默认 true）。"},
        "strict": {"type": "boolean", "description": "doctor 可选严格模式。"},
        "retro_action": {"type": "string", "enum": ["stats", "pending"], "description": "retro 只读动作（默认 stats）。"},
        "days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "retro stats 统计天数。"},
    }
    if coding_enabled:
        read_props["env_key"] = {"type": "string", "description": "env 可选：仓库别名或 guide（省略则返回 env list）。"}
        read_props["topic"] = {"type": "string", "description": "env show 可选专题名（如 logs 或 verification/feature 专题）。"}

    write_kinds = ["idea", "plan", "task", "case", "feedback", "verify", "retro", "resource"]
    if coding_enabled:
        write_kinds.insert(3, "issue")
    write_actions = ["create", "revise", "confirm", "archive", "promote", "publish", "retire", "suite", "record", "reviewed", "run-log", "register", "add"]
    if coding_enabled:
        write_actions.extend(["observe", "update", "decide"])
    write_props = {
        "kind": {"type": "string", "enum": write_kinds, "description": "记录类型（必填）。"},
        "action": {"type": "string", "enum": write_actions, "description": "动作（必填）。"},
        "work": {"type": "string", "description": work_desc},
        "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一）。"},
        "id": {"type": "string", "description": "修订/确认/归档必填记录 ID；verify record 非 observation 模式必填 task ID（observation=true 时省略）。"},
        "rev": {"type": "integer", "minimum": 1, "description": "修订/确认/归档/register/resource add 必填当前修订号。"},
        "title": {"type": "string", "description": "create / record 必填标题。"},
        "body": {"type": "string", "description": "正文内容（JSON 直传，无 shell 转义风险）。"},
        "section": {"type": "string", "description": "plan revise 可选二级标题章节。"},
        "repos": {"type": "array", "items": {"type": "string"}, "description": "可选关联资源别名列表。"},
        "links": {"type": "array", "items": {"type": "string"}, "description": "可选关联记录 ID（如 PLAN-xxx / CASE-xxx@1）。"},
        "depends_on": {"type": "array", "items": {"type": "string"}, "description": "task create 可选前置依赖任务 ID 列表（TASK-xxxxxxxxxxxx）。"},
        "task_type": {"type": "string", "description": "task create 可选任务类型（如 content/quick/delivery）。"},
        "acceptance": {"type": "string", "description": "task create 可选事前客观验收条件。"},
        "suites": {"type": "array", "items": {"type": "string"}},
        "cases": {"type": "array", "items": {"type": "string"}, "description": "verify record（非 observation 模式必填，observation=true 可选）/ case suite 必填用例列表。"},
        "samples": {"type": "object", "description": "verify record（非 observation 模式必填，observation=true 可选）脱敏质检结果对象。"},
        "summary": {"type": "string", "enum": ["smoke", "inspection", "review", "blocked", "observation"]},
        "observation": {"type": "boolean", "description": "verify record 可选：开启无 Task 例行巡检观测模式（透传 --observation，需同时传 env 与 candidate，可省略 id/cases/samples）。"},
        "window": {
            "type": "object",
            "description": "verify record 可选巡检时间窗口对象（含 from、to、coverage）。",
            "properties": {
                "from": {"type": "string"},
                "to": {"type": "string"},
                "coverage": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "env": {"type": "string", "enum": ["local", "test", "dev", "sat", "prod"]},
        "candidate": {"type": "string"},
        "rules": {"type": "object", "description": "case create/revise 质检规则对象。"},
        "tags": {"type": "array", "items": {"type": "string"}, "description": "case create 可选标签。"},
        "suite_name": {"type": "string", "description": "case suite 必填套件名。"},
        "plan_id": {"type": "string", "description": "idea promote 必填目标方案 ID。"},
        "reason": {"type": "string", "description": "archive/retire/decide/run-log 必填原因。"},
        "tokens": {"type": "array", "items": {"type": "string"}, "description": "retro reviewed 必填审阅凭据列表。"},
        "outcome": {"type": "string", "enum": ["merged", "stopped", "rejected"], "description": "retro run-log 必填终态。"},
        "mode": {
            "type": "string",
            "description": (
                "retro run-log 可选模式；resource add 必填读写权限模式（仅允许 'reference' 只读或 'active' 可写，不设默认值）——"
                "属于授权敏感参数，调用前必须先向用户确认，严禁未经用户明确同意自行扩大目录权限。"
            ),
        },
        "resource_key": {"type": "string", "description": "resource register 必填资源别名或名称。"},
        "dir_path": {
            "type": "string",
            "description": (
                "resource add 必填：待向已有 Work 追加的普通目录（kind='dir'）绝对路径（支持 ALIAS=/abs/path 或 /abs/path）。"
                "仅支持已存在的真实目录；属于授权敏感操作，调用前必须先向用户确认目录绝对路径与读写模式（reference / active）。"
            ),
        },
        "key": {"type": "string", "description": "可选幂等请求键（重复重试复用）。"},
        "dry_run": {"type": "boolean", "description": "仅预览校验，不写盘。"},
    }
    if coding_enabled:
        write_props.update(mcp_coding.CODING_TASK_CREATE_PROPERTIES)
        write_props.update({
            "branch": {"type": "string"},
            "priority": {"type": "string", "enum": ["P1", "P2", "P3"], "description": "issue priority。"},
            "fingerprint": {"type": "string", "description": "issue record 可选指纹。"},
            "note": {"type": "string", "description": "issue observe 必填观察内容。"},
            "status": {"type": "string", "enum": ["observing", "deferred", "in-progress", "cancelled", "resolved"], "description": "issue decide 目标状态。"},
            "external_fix": {"type": "string", "description": "issue decide(resolved) 外部修复依据。"},
            "verifies": {"type": "array", "items": {"type": "string"}, "description": "issue decide 关联 VER-*。"},
        })

    task_actions = ["check", "advance", "link", "signoff", "complete", "cancel"]
    if coding_enabled:
        task_actions.insert(2, "deliver")
    task_act_props = {
        "action": {"type": "string", "enum": task_actions, "description": "任务动作（必填）。"},
        "task_id": {"type": "string", "description": "任务 ID（必填，如 TASK-xxxxxxxxxxxx）。"},
        "work": {"type": "string", "description": work_desc},
        "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一）。"},
        "rev": {"type": "integer", "minimum": 1, "description": "除 check 外所有写动作必填当前修订号。"},
        "stage": {"type": "string", "description": "advance 可选目标阶段。"},
        "title": {"type": "string"},
        "body": {"type": "string"},
        "decision": {"type": "string"},
        "acceptance": {"type": "string"},
        "conclusion": {"type": "string"},
        "blocker": {"type": "string"},
        "links": {"type": "array", "items": {"type": "string"}, "description": "link 可选追加关联列表。"},
        "depends_on": {"type": "array", "items": {"type": "string"}, "description": "link 可选追加前置依赖任务 ID 列表（TASK-xxxxxxxxxxxx）。"},
        "remove_depends_on": {"type": "array", "items": {"type": "string"}, "description": "link 可选移除前置依赖任务 ID 列表（closed-loop 仅允许清理已取消或缺失上游）。"},
        "cases": {"type": "array", "items": {"type": "string"}, "description": "advance 替换验收用例范围。"},
        "suites": {"type": "array", "items": {"type": "string"}},
        "digest": {"type": "string", "description": "signoff 必填：来自 check 返回的当前 review_digest（严禁未获用户批准自行调用）。"},
        "reason": {"type": "string", "description": "cancel/降级原因。"},
        "closeout": {"type": "boolean", "description": "check 可选：聚合收尾清单。"},
        "key": {"type": "string", "description": "可选幂等请求键。"},
        "dry_run": {"type": "boolean", "description": "仅预览校验，不写盘。"},
    }
    if artifact_enabled:
        task_act_props["artifacts"] = {
            "type": "array", "items": {"type": "string"}, "maxItems": 32,
            "description": "advance 可选：要锁定 SHA-256 的产物路径列表（如 ready/<slug>/article.md 或 alias:path）。",
        }
    if coding_enabled:
        task_act_props.update(mcp_coding.CODING_TASK_ADVANCE_PROPERTIES)

    init_props = {
        "work": {"type": "string", "description": "新 Work 短名（必填，小写英文/数字/连字符，如 studio、my-blog）。"},
        "pack": {"type": "string", "enum": pack_enum, "description": pack_desc},
        "workspace_dir": {"type": "string", "description": "本地创作/交付文件落盘目录绝对路径（media 推荐必填，自动挂载为 workspace 资源）。"},
        "no_repo": {"type": "boolean", "description": "是否显式使用无目录/无代码仓模式（默认 false）。"},
        "dir_paths": {"type": "array", "items": {"type": "string"}, "description": "挂载多个可写本地目录资源（格式 ALIAS=/abs/path 或 /abs/path）。"},
        "ref_dir_paths": {"type": "array", "items": {"type": "string"}, "description": "挂载只读本地目录资源（格式 ALIAS=/abs/path 或 /abs/path）。"},
        "dry_run": {"type": "boolean", "description": "仅预览将生成的配置，不落盘。"},
    }
    if coding_enabled:
        init_props["repo_paths"] = {"type": "array", "items": {"type": "string"}, "description": "coding 挂载主力开发代码仓（格式 ALIAS=/abs/path 或 /abs/path）。"}
        init_props["ref_paths"] = {"type": "array", "items": {"type": "string"}, "description": "coding 挂载只读参考代码仓（格式 ALIAS=/abs/path 或 /abs/path）。"}

    return [
        {
            "name": "workhub_resolve",
            "description": (
                "列出本机 WorkHub 已注册的 Work、资源与可用 Pack（available_packs），或根据当前项目绝对路径 cwd 反查命中的 Work。"
                "仅用于本地 WorkHub 工作流归属判断；不要用于外部 GitHub/Linear/Jira 查询。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "cwd": {"type": "string", "description": "当前项目或目录的绝对路径，用于自动反查所属 Work。"},
                    "include_archived": {"type": "boolean", "description": "是否包含已归档 Work（默认 false）。"},
                },
            },
        },
        {
            "name": "workhub_init",
            "description": (
                "首次接入或需要新建独立工作空间时，按用户指定的 work 名称与 pack 类型初始化新的 WorkHub Work（免命令行）。"
                "调用前必须先向用户确认 work 名称、所选 pack 及本地目录读写权限边界。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": init_req,
                "properties": init_props,
            },
        },
        {
            "name": "workhub_context",
            "description": (
                "一次性获取当前 Work 的核心红线、个人规则、领域 Pack 规则、项目规则、可用技能目录与活跃记录索引。"
                "在本地项目或创作空间开工、切换任务或进入盲审前优先调用（非 WorkHub 托管目录请忽略）。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": context_props,
            },
        },
        {
            "name": "workhub_read",
            "description": (
                "统一受限只读入口：按 target 读取 WorkHub 记录（支持跨类型混查）、技能正文、待办与 DAG 就绪/阻塞总览（dashboard）、历史检索（search）、"
                "5 行交付摘要（summary）、工作空间状态/自检/复盘遥测（status/doctor/retro）及环境专题地图（env）。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target"],
                "properties": read_props,
            },
        },
        {
            "name": "workhub_record_write",
            "description": (
                "受控写入 WorkHub 受管记录（idea/plan/task/issue/case/suite/feedback/verify/retro/resource）。"
                "正文通过 body JSON 字段直传，无需 shell 转义；修改/确认必须显式传当前 rev，且遵守人工授权红线。"
                "其中 kind='resource', action='add' 仅支持向已有 Work 追加普通目录（kind='dir'），且属于授权敏感操作——"
                "调用前必须先向用户确认目录绝对路径与读写模式（reference 只读 / active 可写），严禁未经用户明确同意自行扩大目录权限。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": write_req,
                "properties": write_props,
            },
        },
        {
            "name": "workhub_task_action",
            "description": (
                "受控执行 WorkHub 任务核验与状态流转：check、advance、deliver、link、signoff、complete、cancel。"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": task_act_req,
                "properties": task_act_props,
            },
        },
    ]


def _review_tool_specs(*, default_work=None, pack_filter=None, coding_enabled=True):
    work_desc = _work_hint(default_work)
    ctx_props = {
        "task": {"type": "string", "description": "待审任务 ID（必填）。"},
        "work": {"type": "string", "description": work_desc},
        "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一）。"},
        "view": {"type": "string", "enum": ["review"], "description": "固定为 review。"},
    }
    if coding_enabled:
        ctx_props["trees"] = {"type": "array", "items": {"type": "string"}, "description": "coding 盲审绑定工作树路径（单仓 PATH 或跨仓 ALIAS=PATH）。"}
    return [
        {
            "name": "workhub_context",
            "description": "独立盲审只读上下文（review profile）：仅返回指定任务的盲审视角、验收条件、关联冻结快照与允许的审查技能。",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["task"],
                "properties": ctx_props,
            },
        },
        {
            "name": "workhub_read",
            "description": "独立盲审只读读取（review profile）：仅允许读取冻结方案（view=review）、锁定版本用例/套件及当前任务允许的审查技能（含动态 style-*）。",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target"],
                "properties": {
                    "target": {"type": "string", "enum": ["record", "skill"], "description": "仅允许 record 或 skill（必填）。"},
                    "work": {"type": "string", "description": work_desc},
                    "cwd": {"type": "string", "description": "当前项目绝对路径（与 work 二选一）。"},
                    "kind": {"type": "string", "enum": list(RECORD_KINDS_REVIEW), "description": "record 必填：仅允许 plan / case / suite。"},
                    "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20, "description": "record 必填记录 ID 列表。"},
                    "version": {"type": "integer", "minimum": 1, "description": "case/suite 必填锁定版本号；plan 可选。"},
                    "section": {"type": "string"},
                    "outline": {"type": "boolean"},
                    "view": {"type": "string", "enum": ["review"]},
                    "skill_name": {"type": "string", "description": "skill 必填：允许的审查技能或任务指定的 style-* 技能。"},
                    "file": {"type": "string", "description": "skill 可选参考文件相对路径。"},
                    "task": {"type": "string", "description": "读取动态 style-* 盲审技能时传入待审任务 ID。"},
                },
            },
        },
    ]


def build_server(*, root=None, profile="default", default_work=None, pack_filter=None):
    svc = HomeWorkflowService(root=root, profile=profile, default_work=default_work, pack_filter=pack_filter)
    instructions = REVIEW_INSTRUCTIONS if profile == "review" else DEFAULT_INSTRUCTIONS
    if pack_filter:
        instructions = f"{instructions}\n当前 MCP 实例已限定只暴露 pack='{pack_filter}' 的工作空间与能力。"
    if default_work:
        instructions = f"{instructions}\n当前 MCP 实例默认绑定 Work='{default_work}'。"
    name = SERVER_NAME if profile == "default" else f"{SERVER_NAME}-review"
    return McpServer(
        name=name,
        version=SERVER_VERSION,
        instructions=instructions,
        tool_specs=svc.tool_specs(),
        tool_handler=svc.dispatch,
    )
