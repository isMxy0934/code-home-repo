"""固定的命令契约。参数错误、业务拒绝和存储错误都返回同一个 JSON 信封。"""
import argparse
import functools
import json
import os
import re
import sqlite3
import sys
import time
from collections import namedtuple
from datetime import datetime, timezone

from . import artifacts, bootstrap, context_view, dag, evidence, records, operations, packs, registry, telemetry
from .core import (CLOSED, FOLDERS, ROOT, Error, brief, encode, locked, require, safe, slug, text, without_private)
from .store import opened
from .workspace import Workspace


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self._argv = ()

    def parse_args(self, args=None, namespace=None):
        self._argv = tuple(args) if args is not None else ()
        return super().parse_args(args, namespace)

    def _target_parser(self):
        cur = self
        idx = 0
        while idx < len(self._argv):
            choices = None
            for act in getattr(cur, "_actions", ()):
                if isinstance(act, argparse._SubParsersAction):
                    choices = act.choices
                    break
            if not choices or self._argv[idx] not in choices:
                break
            cur = choices[self._argv[idx]]
            idx += 1
        return cur

    def error(self, message):
        target = self._target_parser()
        sub_choices = None
        for act in getattr(target, "_actions", ()):
            if isinstance(act, argparse._SubParsersAction):
                sub_choices = sorted(act.choices)
                break
        opts = sorted(k for k in target._option_string_actions if k.startswith("--") and k != "--help")
        if sub_choices:
            hint = f"可用子命令：{' '.join(sub_choices)}（或用 --help 查看用法）。"
        elif opts:
            hint = f"当前命令可用选项：{' '.join(opts)}（或用 --help 查看用法）。"
        else:
            hint = "请使用对应命令的 --help 查看用法。"
        detail = " ".join((message or "").split())[:240]
        prefix = f"参数错误（{detail}）。" if detail else "参数错误。"
        raise Error("INVALID_INPUT", prefix + hint)


def parser(tree_flags=()):
    registry.ensure_extensions()
    p = Parser(prog="wf", description="Home Repo 工作流。默认输出 JSON，--work 和 --json 可放在命令前后。")
    p.add_argument("--work", help="Work 短名，也可以使用 WF_WORK")
    p.add_argument("--json", action="store_true", help="输出版本化 JSON（默认）")
    groups = p.add_subparsers(dest="group", required=True)

    def group(name, help_text):
        return groups.add_parser(name, help=help_text).add_subparsers(dest="action", required=True)

    def command(sub, name, desc, *, write=False, revision=False, payload=None, idempotent=True):
        q = sub.add_parser(name, help=desc, description=desc)
        q.set_defaults(write=write or revision)
        if write or revision:
            q.add_argument("--dry-run", action="store_true", help="预览，不写主文件或磁盘索引")
            if idempotent:
                q.add_argument("--key", help="幂等请求键")
        if revision:
            q.add_argument("id")
            q.add_argument("--rev", type=int, required=True, help="当前修订号")
        if payload:
            q.add_argument("--input", choices=["-"], help="标准输入 JSON，" + payload)
        return q

    def filters(q):
        q.add_argument("--query", "-q")
        q.add_argument("--repo", "--resource", dest="repo")
        q.add_argument("--status")
        q.add_argument("--limit", type=int, default=30)
        q.add_argument("--offset", type=int, default=0)

    w = group("work", "创建、选择和归档工作空间")
    command(w, "list", "列出 Work")
    command(w, "resolve", "解析当前 Work")
    q = command(w, "show", "查看 Work 元数据与资源清单（需规则与技能目录请用 ./wf context 或加 --with-context）")
    q.add_argument("name", nargs="?")
    q.add_argument("--with-context", action="store_true", help="附带规则与能力目录")
    command(w, "rules", "查看当前 Work 的项目专属红线与工具路由").add_argument("name", nargs="?")
    q = command(w, "create", "创建 Work 并关联已登记仓库")
    q.add_argument("name")
    q.add_argument("--repo", action="append", default=[])
    q.add_argument("--dry-run", action="store_true")
    for action in ("archive", "restore"):
        q = command(w, action, "归档或恢复 Work，不删除工作数据")
        q.add_argument("name")
        q.add_argument("--rev", type=int, required=True)
        q.add_argument("--dry-run", action="store_true")
    r = group("repo", "[coding] 解析当前 Work 的代码仓库（通用命令请优先用 resource）")
    command(r, "list", "列出已关联仓库")
    command(r, "resolve", "按别名或完整名称定位").add_argument("key")
    q = command(r, "register", "将仓库清单中的仓库关联到 Work，不克隆或变更权限")
    q.add_argument("key")
    q.add_argument("--rev", required=True, type=int)
    q.add_argument("--dry-run", action="store_true")
    res_g = group("resource", "解析当前 Work 的泛化资源（git 仓或本地目录）")
    command(res_g, "list", "列出当前 Work 关联的资源").add_argument("--kind", choices=["git", "dir"])
    command(res_g, "resolve", "按别名或名称定位资源").add_argument("key")
    q = command(res_g, "register", "将资源清单中的资源关联到 Work，不克隆或变更权限")
    q.add_argument("key")
    q.add_argument("--rev", required=True, type=int)
    q.add_argument("--dry-run", action="store_true")
    q = command(res_g, "add", "向已有 Work 追加本地普通目录资源（kind=dir）", write=True)
    q.add_argument("--dir-path", required=True, metavar="[ALIAS=]PATH",
                   help="待挂载的本地目录绝对路径（支持 ALIAS=/abs/path 或 /abs/path）")
    q.add_argument("--mode", required=True, choices=["reference", "active"],
                   help="读写权限模式（必填：reference 只读 / active 可写，不设默认值）")
    q.add_argument("--rev", required=True, type=int, help="当前 Work 修订号")
    env = group("env", "[coding] 环境说明与本地服务/测试操作")
    command(env, "list", "列出环境能力")
    q = command(env, "show", "查看 guide 或指定仓库的 logs、功能验证地图")
    q.add_argument("key")
    q.add_argument("--topic", default="logs")
    operations.register(groups, group, env, tree_flags)
    q = groups.add_parser("init", help="初始化新的工作空间（Work，按公司/业务域/副业命名，统一管理多个协同仓库或创作资源）")
    q.add_argument("name", nargs="?", help="工作空间名称（必填，如公司名、产品域或副业名，例如 acme / studio）")
    q.add_argument("--pack", default="coding", help="工作流领域包（默认 coding，支持自定义 Pack）")
    q.add_argument("--no-repo", action="store_true", help="初始化无代码仓工作空间（repos: []）")
    q.add_argument("--repo-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 接入本机主力开发仓（active），可重复指定多个协同仓库")
    q.add_argument("--ref-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 接入本机只读参考仓（reference），可重复指定")
    q.add_argument("--dir-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 挂载本机可写目录资源（kind=dir, active），可重复指定")
    q.add_argument("--ref-dir-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 挂载本机只读目录资源（kind=dir, reference），可重复指定")
    q.add_argument("--worktree-dir", metavar="PATH", help="自定义 worktreeBaseDir 绝对路径")
    q.add_argument("--local-origin", action="store_true",
                   help="为缺少 origin 的纯本地 active 仓自动建本地裸远端（.local/remotes/）、初始提交与通用测试门禁")
    q.add_argument("--closed-loop", metavar="BRANCH",
                   help="直接启用自治闭环模式（autonomy.mode=closed-loop），指定非默认隔离目标分支（如 auto-dev）")
    q.add_argument("--protected-path", action="append", default=[], metavar="GLOB",
                   help="配合 --closed-loop 声明受保护路径 glob（可重复指定）")
    q.add_argument("--dry-run", action="store_true", help="预览将生成的配置，不写盘")
    q = groups.add_parser("demo", help="在隔离沙盒中体验多仓工作空间闭环，或用 --setup 落地可交互示例 Work")
    q.add_argument("--setup", action="store_true", help="将脱敏示例写入 work/demo（或 --work 指定名）")
    q.add_argument("--dry-run", action="store_true", help="配合 --setup 预览将写入的文件")
    q = groups.add_parser("doctor", help="离线检查当前 Work 的关联和本地能力")
    q.add_argument("--local", action="store_true")
    q.add_argument("--strict", action="store_true")
    q = groups.add_parser("dashboard", help="汇总进行中的任务、遗留问题、计划、想法与陈旧项")
    q.add_argument("--stale-days", type=int, default=7, help="超过指定天数未更新则列入 stale 提示（默认 7 天）")
    q = groups.add_parser("context", help="一次获取当前工作上下文（规则、能力目录、资源提示与活跃记录索引；历史检索用 search，看原文用 show）")
    q.add_argument("--task", help="定位已有任务（也可通过 WF_TASK 环境变量传入）")
    q.add_argument("--view", choices=["default", "review"], default="default",
                   help="上下文视角：default（工作视角）或 review（独立审查视角，隔离历史审查意见与开发交接备注）")
    q.add_argument("--resource", help="限定关联仓库或目录资源别名（用于参考过滤，不改变 Task 范围或权限）")
    q.add_argument("--topic", help="按关键词筛选活跃记录索引（仅查活跃项；历史/归档检索请用 ./wf search --query）")
    q.add_argument("--limit", type=int, default=5, help="最多返回的活跃参考索引条数（默认 5，上限 20）")
    for ext in registry.cli_extensions():
        reg_ctx = ext.get("register_context_flags")
        if reg_ctx:
            reg_ctx(q)
    q = groups.add_parser("search", help="搜索当前 Work 的全部记录（默认包含已归档/历史记录；参数用 --resource/--repo 与 --query）")
    filters(q)
    q.add_argument("--kind", choices=sorted(FOLDERS))
    command(group("index", "本地索引"), "rebuild", "从文件重建索引")
    for kind in FOLDERS:
        sub = group(kind, dict(task="任务", issue="问题", plan="方案", case="用例",
                               suite="套件", verify="验收摘要", idea="想法", feedback="工作流反馈")[kind])
        list_p = command(sub, "list", "按资源/仓库、状态、关键词分页查询")
        filters(list_p)
        if kind == "task":
            list_p.add_argument("--ready", action="store_true",
                                help="仅列出活跃、前置依赖全部完成（done）且未停机的可领单任务")
        if kind == "feedback":
            list_p.add_argument("--link", help="仅列出关联到指定记录 ID 的批注/反馈")
        q = command(sub, "show", "查看记录详情与反向关联；传多个 ID 时批量返回精简摘要")
        q.add_argument("id", nargs="+", help="单个 ID 查看详情；多个 ID 批量返回精简摘要（不吐大正文）")
        if kind in ("plan", "case", "suite"):
            q.add_argument("--version", type=int)
            q.add_argument("--view", choices=("default", "review"), default="default",
                           help="review 视图仅返回冻结快照，隔离反向引用、归档状态与交付结论")
        if kind == "plan":
            q.add_argument("--section", help="仅读取指定二级标题下的正文")
            q.add_argument("--outline", action="store_true", help="仅返回元信息、章节目录与反向关联，不返回正文")
        if kind == "issue":
            q.add_argument("--recent", type=int, help="仅返回最近 N 条 observations（默认超 5 条时仅返回最近 5 条）")
            q.add_argument("--all", action="store_true", help="返回全部 observations，不截断")
        if kind == "suite":
            q.add_argument("--expand", action="store_true", help="展开固定版本套件中的全部用例步骤与判据")
            continue
        if kind == "verify":
            q = command(sub, "compare", "同一口径下比较两条记录")
            q.add_argument("left")
            q.add_argument("right")
            verify_payload = (
                '仅允许 samples、summary（枚举：smoke|inspection|review|blocked|observation）、window；'
                '功能检查示例（需配 --case）：{"samples":{"CASE-xxxxxxxxxxxx@1":{"status":"pass"}}}；'
                '比例检查样本字段：total/errors/coverage/snapshot；'
                '例行巡检示例（需配 --observation --env <env> --candidate <ver>）：'
                '{"summary":"inspection","window":{"from":"2026-01-01T00:00:00Z","to":"2026-01-02T00:00:00Z","coverage":true}}'
            )
            for action in ("run", "record"):
                q = command(sub, action, "离线聚合样本回测" if action == "run" else "登记脱敏摘要",
                            write=True, payload=verify_payload if action == "record" else None)
                q.add_argument("--task")
                q.add_argument("--env", choices=evidence.ENVIRONMENTS)
                q.add_argument("--candidate")
                q.add_argument("--baseline")
                q.add_argument("--case", action="append", default=[])
                q.add_argument("--suite")
                q.add_argument("--config", default="default")
                q.add_argument("--supersedes")
                if action == "record":
                    q.add_argument("--observation", action="store_true", help="允许无 Task 的例行观测（需同时传 --env 与 --candidate）")
                else:
                    q.add_argument("--dataset", required=True, help="已审核的离线数据集 ID")
            continue
        payload = (
            'body 和 rules；功能检查示例：{"body":"质检说明","rules":{"runner":"checklist-v1"}}；'
            '比例检查示例（max_rate 与 max_errors 二选一，可选 hours/require_peak）：'
            '{"body":"...","rules":{"metric":"timeout","min_samples":100,"max_rate":0.02,"snapshot":"v1"}}'
            if kind == "case" else '示例：{"body":"正文说明"}'
        )
        q = command(sub, "record" if kind in ("issue", "feedback") else "create", "新建记录", write=True, payload=payload)
        q.add_argument("--repo", "--resource", dest="repo", action="append", default=[])
        q.add_argument("--title", required=True)
        q.add_argument("--link", action="append", default=[])
        if kind in ("idea", "feedback"):
            command(sub, "archive", "归档记录", revision=True).add_argument("--reason", required=True)
            if kind == "idea":
                command(sub, "promote", "标记已转为方案", revision=True).add_argument("--plan", required=True)
        if kind == "task":
            create_p = q
            create_p.add_argument("--suite", action="append", default=[], help="展开固定版本套件，允许重复指定")
            create_p.add_argument("--type", default=None, help="任务类型（未指定时取当前 Pack 的默认任务类型）")
            create_p.add_argument("--env", choices=evidence.ENVIRONMENTS, default="local")
            create_p.add_argument("--candidate")
            create_p.add_argument("--acceptance", help="验收条件，轻量改动可使用默认验收要求")
            create_p.add_argument("--branch")
            create_p.add_argument("--pr", action="append", default=None,
                                  help="关联 PR（正整数如 1526 或 repo#num，可逗号分隔或重复传）")
            create_p.add_argument("--depends-on", action="append", default=[],
                                  help="前置依赖任务 ID（TASK-xxxxxxxxxxxx，可逗号分隔或重复传）")
            for action, desc in (
                ("context", "兼容入口：按条件定位并返回完整任务上下文（日常推荐 ./wf context --task <ID>）"),
                ("resolve", "轻量定位任务，仅返回摘要 ID/状态，不拉取规则与技能"),
            ):
                q = command(sub, action, desc)
                q.add_argument("id", nargs="?")
                q.add_argument("--task")
                q.add_argument("--pr", action="append", default=None, help="按 PR 筛选（正整数如 1526 或 repo#num，可重复）")
                q.add_argument("--commit")
                for key in ("branch", "repo", "query", "issue"):
                    q.add_argument("--" + key)
            check_p = command(sub, "check", "实时核验交付条件并返回逐项缺口，未就绪时退出码 4")
            check_p.add_argument("id")
            check_p.add_argument("--closeout", action="store_true",
                                 help="聚合收尾清单（缺口、当前 rev、未归档 Plan/Idea/Issue、分支与仓库路径）")
            summary_p = command(sub, "summary", "输出 5 行脱敏单源交付摘要（供外部台账或 PR 直接复用）")
            summary_p.add_argument("id")
            summary_p.add_argument("--format", choices=["markdown", "json"], default="markdown",
                                   help="输出格式（默认 markdown，仍包裹在统一 JSON 信封中）")
            signoff_p = command(sub, "signoff", "经用户明确批准当前版本成品后，核对并写入人工签收凭据（严禁 Agent 未获批准自行调用）",
                                revision=True, idempotent=False)
            signoff_p.add_argument("--digest", required=True, help="来自 ./wf task check <ID> 的当前 review_digest")
            complete_p = command(sub, "complete", "检查通过后完成", revision=True)
            complete_p.add_argument("--pr", action="append", default=None,
                                    help="可选：完成时顺带登记 PR（正整数或 repo#num，可逗号分隔或重复传）")
            complete_p.add_argument("--conclusion", help="可选：完成时顺带记录交付结论")
            deliver_p = command(sub, "deliver", "向已完成任务追加事后交付事实（PR/结论/上线备注），不改动既有验收凭据", revision=True)
            deliver_p.add_argument("--pr", action="append", default=None,
                                   help="登记或更新关联 PR（正整数或 repo#num，可逗号分隔或重复传）")
            deliver_p.add_argument("--conclusion", help="补充或更新交付结论摘要")
            deliver_p.add_argument("--note", help="追加一条带时间戳的事后交付/上线备注")
            command(sub, "cancel", "保留取消决定", revision=True).add_argument("--reason", required=True)
            q = command(sub, "link", "追加关联或固定版本套件", revision=True)
            q.add_argument("--link", action="append", default=[])
            q.add_argument("--suite", action="append", default=[], help="追加固定版本套件")
            q.add_argument("--depends-on", action="append", default=[],
                           help="追加前置依赖任务 ID（TASK-xxxxxxxxxxxx，可逗号分隔或重复传）")
            q.add_argument("--remove-depends-on", action="append", default=[],
                           help="移除已有前置依赖任务 ID（closed-loop 仅允许清理已取消或缺失上游）")
            advance_p = command(sub, "advance", "更新阶段、决策、阻塞、验收或结论", revision=True)
            advance_p.add_argument("--stage", help="目标阶段（由当前任务类型的已注册状态机校验）")
            advance_p.add_argument("--env", choices=evidence.ENVIRONMENTS, help="切换验收环境，旧证据失效")
            advance_p.add_argument("--add-repo", action="append", default=[], help="追加本 Work 的仓库")
            advance_p.add_argument("--case", action="append", default=[], help="替换验收范围，保留未变更用例的证据")
            advance_p.add_argument("--suite", action="append", default=[], help="和 --case 一起指定完整的新验收范围")
            advance_p.add_argument("--pr", action="append", default=None,
                                   help="关联 PR（正整数或 repo#num，可逗号分隔或重复传）")
            advance_p.add_argument("--artifact", action="append", default=[], metavar="PATH",
                                   help="锁定显式交付产物文件相对路径（如 drafts/ep01.md 或 alias:path），锁外计算 SHA-256")
            advance_p.add_argument("--title", help="更新任务标题（如范围演进后同步对齐）")
            advance_p.add_argument("--body", help="更新任务说明正文（传空串可清空旧正文）")
            for key in ("candidate", "decision", "acceptance", "conclusion", "branch", "blocker"):
                advance_p.add_argument("--" + key)
            for ext in registry.cli_extensions():
                fn = ext.get("register_task_flags")
                if fn:
                    fn(create_p, advance_p, complete_p)
        if kind == "issue":
            q.add_argument("--fingerprint")
            q.add_argument("--priority", choices=["P1", "P2", "P3"], default="P3")
            q.add_argument("--reason", help="已取消问题再次登记的理由")
            q = command(sub, "update", "调整活跃问题的优先级", revision=True)
            q.add_argument("--priority", choices=["P1", "P2", "P3"], required=True)
            q.add_argument("--reason", required=True)
            command(sub, "observe", "追加一条观察", revision=True).add_argument("--note", required=True)
            q = command(sub, "decide", "记录人工处置", revision=True)
            q.add_argument("--status", choices=["observing", "deferred", "in-progress", "cancelled", "resolved"],
                           required=True)
            q.add_argument("--reason", required=True)
            q.add_argument("--external-fix", help="外部或历史修复依据（如 PR/提交/运维变更），仅 resolved 可用")
            q.add_argument("--verify", action="append", default=[],
                           help="配合 --external-fix 关联已核验的 prod 观测或验证摘要 VER-*")
            command(sub, "history", "查询观察记录").add_argument("id")
        if kind in ("case", "plan"):
            if kind == "case":
                q.add_argument("--tag", action="append", default=[])
                command(sub, "validate", "校验用例规则").add_argument("id")
                q = command(sub, "recommend", "按任务仓库与功能标签推荐用例")
                q.add_argument("--task", required=True)
                q.add_argument("--tag", action="append", default=[])
                q = command(sub, "suite", "发布固定版本套件", write=True)
                q.add_argument("name")
                q.add_argument("--case", action="append", required=True)
                q.add_argument("--rev", type=int)
            q = command(sub, "revise", "修订后回到草稿", revision=True,
                        payload="title、" + payload if kind == "case" else payload)
            q.add_argument("--section", help="替换指定二级标题下的正文")
            command(sub, "publish" if kind == "case" else "confirm", "冻结当前版本", revision=True)
            command(sub, "retire" if kind == "case" else "archive", "保留所有历史版本",
                    revision=True).add_argument("--reason", required=True)
    return p


def _age_days(stamp, ref):
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        if len(stamp) == 10 and stamp[4] == "-" and stamp[7] == "-":
            dt = datetime.fromisoformat(stamp + "T00:00:00+00:00")
        else:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((ref - dt).total_seconds() // 86400))
    except ValueError:
        return None


def query(store, ws, a):
    kind, action = a.group, a.action
    if kind == "context":
        return context_view.assemble_context(store, ws, a)
    if action == "rebuild":
        return dict(records=store.db.execute("SELECT count(*) FROM docs").fetchone()[0], fts5=store.fts)
    if kind == "dashboard":
        require(a.stale_days > 0, "--stale-days 必须是正整数。")
        ref = datetime.now(timezone.utc)
        wf = registry.workflow_for(store.work)
        result, stale_items = {}, []
        for name in ("task", "issue", "plan", "idea"):
            if name not in wf.entities:
                continue
            raw_rows = [registry.apply_view(x, store.work) for x in store.find(name) if x["status"] not in CLOSED | {"reference", "deferred"}]
            rows = []
            for x in raw_rows:
                row = brief(x)
                if name == "plan" and x.get("created"):
                    row["created"] = x["created"]
                rows.append(row)
            result[name] = dict(count=len(rows), items=rows[:20])
            for row in rows:
                age = _age_days(row.get("updated"), ref)
                if age is not None and age >= a.stale_days:
                    stale_items.append(dict(row, stale_days=age))
        stale_items.sort(key=lambda item: (-item["stale_days"], item["id"]))
        result["stale"] = dict(threshold_days=a.stale_days, count=len(stale_items), items=stale_items[:20])
        if "retro" in wf.entities:
            result["open_feedback_count"] = store.db.execute(
                "SELECT count(*) FROM docs WHERE kind='feedback' AND status='open'"
            ).fetchone()[0]
        if "task" in wf.entities:
            all_tasks = [registry.apply_view(x, store.work) for x in store.find("task")]
            dag_out, plan_progress = dag.summarize_dag_with_plans(store, all_tasks, work=store.work)
            result["dag"] = dag_out
            if "plan" in result:
                for p in result["plan"]["items"]:
                    prog = plan_progress.get(p["id"])
                    if prog:
                        p["dag_progress"] = prog
        return result
    if action == "list" or kind == "search":
        require(0 < a.limit <= 100 and 0 <= a.offset < 2**63, "分页范围无效。")
        repo = ws.resource(a.repo, store.work)["alias"] if a.repo else None
        qtext = text(a.query) if a.query else None
        if kind == "task" and getattr(a, "ready", False):
            all_rows = store.find("task", status=a.status, exclude_statuses=() if a.status else CLOSED,
                                  repo=repo, query=qtext, limit=None, offset=0,
                                  include_history=True, with_match_info=bool(qtext))
            ready_rows = []
            for row in all_rows:
                view_row = registry.apply_view(row, store.work)
                if view_row["status"] in CLOSED:
                    continue
                ev = dag.evaluate_dependencies(store, view_row)
                if ev["ready"] and not dag.stall_reasons(store, view_row, dep_eval=ev, work=store.work):
                    ready_rows.append(row)
            page = ready_rows[a.offset:a.offset + a.limit]
            items = []
            for x in page:
                item = context_view.brief_with_match(x, store.work)
                if x.get("depends_on"):
                    item["depends_on"] = list(x["depends_on"])
                items.append(item)
            return dict(items=items, next_offset=a.offset + a.limit if len(ready_rows) > a.offset + a.limit else None)
        linked_filter = getattr(a, "link", None) if kind == "feedback" else None
        rows = store.find(a.kind if kind == "search" else kind, status=a.status, repo=repo,
                          query=qtext, linked=linked_filter, limit=a.limit + 1, offset=a.offset,
                          include_history=True, with_match_info=bool(qtext))
        items = []
        for x in rows[:a.limit]:
            item = context_view.brief_with_match(x, store.work)
            if kind in ("plan", "task") and x.get("created"):
                item["created"] = x["created"]
            if kind == "feedback":
                item["links"] = list(x.get("links") or ())
                item["body"] = x.get("body", "")
            items.append(item)
        return dict(items=items, next_offset=a.offset + a.limit if len(rows) > a.limit else None)
    if kind == "doctor":
        registry.run_doctor_hooks(store.work)
        wf = packs.resolve_workflow(store.work)
        packs.validate_autonomy_repos(wf, ws.repos(store.work))
        broken = []
        for src, dst in store.db.execute("SELECT src,dst FROM edges WHERE dst NOT IN (SELECT uid FROM docs)"):
            broken.append([src, dst])
        require(not broken, "存在无法解析的关联。", "INVALID_DATA", missing=broken)
        dag.doctor_check_dag(store)
        orphaned = []
        for t in store.find("task"):
            if t["status"] in CLOSED:
                continue
            tspec = wf.task_types.get(t["type"])
            if tspec is None or tspec.resolve_stage(t["status"]) is None:
                orphaned.append(dict(id=t["id"], type=t["type"], status=t["status"]))
        require(not orphaned, "存在活跃任务的阶段或类型未在当前 workflow.json 中定义。",
                "INVALID_DATA", orphaned_tasks=orphaned)
        return dict(work=store.work["name"], pack=wf.pack, repos=store.work["repos"], fts5=store.fts,
                    records=store.db.execute("SELECT count(*) FROM docs").fetchone()[0],
                    isolation="local-unenforced", runners=list(evidence.RUNNERS))
    if action in ("context", "resolve"):
        if a.repo:
            a.repo = ws.resource(a.repo, store.work)["alias"]
        task = registry.apply_view(records.resolve_task(store, a), store.work)
        if action == "context":
            return context_view.task_context_payload(store, ws, task, a)
        return brief(task)
    if action == "compare":
        return evidence.compare(store.get(a.left, kind), store.get(a.right, kind))
    if action == "recommend":
        task = store.get(a.task, "task")
        tags = set(a.tag)
        return [brief(x) for x in store.find(kind, status="published")
                if set(x["repos"]).issubset(task["repos"])
                and (not tags or tags & set(x["tags"]))]
    if action == "show" and isinstance(a.id, list) and len(a.id) > 1:
        require(getattr(a, "version", None) is None and not getattr(a, "section", None)
                and not getattr(a, "expand", False),
                "批量 show 仅返回精简摘要，不支持与 --version / --section / --expand 同用。")
        if kind in ("case", "suite") and getattr(a, "view", "default") == "review":
            raise Error("INVALID_INPUT", f"review 视图读取 {kind} 仅支持单条并显式指定锁定 --version。")
        batch_review = kind == "plan" and getattr(a, "view", "default") == "review"
        items = []
        for uid in a.id:
            doc = registry.apply_view(store.get(uid, kind), store.work)
            if batch_review:
                item = dict(
                    id=doc["id"], kind="plan", view="review",
                    title=doc["title"], version=doc.get("version"), repos=doc.get("repos", []),
                )
                heads = records.markdown_headings(doc.get("body", ""))
                if heads:
                    item["headings"] = heads
                items.append(item)
                continue
            item = brief(doc)
            if kind == "plan":
                heads = records.markdown_headings(doc.get("body", ""))
                if heads:
                    item["headings"] = heads
                if doc.get("reason"):
                    item["reason"] = doc["reason"][:200]
            elif kind == "issue":
                obs = doc.get("observations", [])
                item["observations_total"] = len(obs)
                if obs:
                    item["last_observation"] = obs[-1]
                if doc.get("last_seen"):
                    item["last_seen"] = doc["last_seen"]
            elif kind == "task":
                for field in ("type", "pr", "blocker", "conclusion"):
                    if doc.get(field) is not None and doc.get(field) != "":
                        item[field] = doc[field][:200] if isinstance(doc[field], str) else doc[field]
                dag.attach_task_fields(store, item, doc)
            elif kind == "idea" and doc.get("body"):
                item["summary"] = doc["body"][:160]
            items.append(item)
        out_batch = dict(items=items, count=len(items))
        if batch_review:
            out_batch["view"] = "review"
        return out_batch
    single_id = a.id[0] if isinstance(a.id, list) else a.id
    obj = registry.apply_view(store.get(single_id, kind), store.work)
    if action == "check":
        return evidence.check_closeout(store, obj) if getattr(a, "closeout", False) else evidence.check(store, obj)
    if action == "summary":
        return records.task_summary(store, obj, fmt=getattr(a, "format", "markdown"))
    if action == "history":
        return obj["observations"]
    if action == "validate":
        require(obj["body"], "缺少用例说明。")
        return dict(valid=True, rules=evidence.rules(obj["rules"]))
    current_obj = obj
    is_review_view = kind in ("plan", "case", "suite") and getattr(a, "view", "default") == "review"
    outline_only = kind == "plan" and getattr(a, "outline", False)
    pinned_version = getattr(a, "version", None)
    if is_review_view and kind in ("case", "suite"):
        require(pinned_version is not None, f"review 视图读取 {kind} 必须显式指定锁定 --version。")
    if pinned_version is not None:
        snap = evidence.pinned(store, single_id + "@" + str(pinned_version), kind)
        obj = dict(id=single_id, kind=kind, **snap)
    if kind == "suite" and getattr(a, "expand", False):
        ver = pinned_version if pinned_version is not None else obj["version"]
        pinned_suite = evidence.pinned(store, f"{single_id}@{ver}", "suite")
        expanded = []
        for cref in pinned_suite["cases"]:
            cid, _, cver = cref.partition("@")
            case_doc = store.get(cid, "case")
            snap = evidence.pinned(store, cref, "case")
            entry = dict(
                ref=cref, id=cid, version=int(cver), title=snap["title"], repos=case_doc["repos"],
                tags=snap.get("tags", []), rules=snap["rules"], body=snap["body"],
                published=snap.get("published"),
            )
            if not is_review_view:
                entry["links"] = case_doc.get("links", [])
            expanded.append(entry)
        obj = dict(obj, version=ver, cases=pinned_suite["cases"], expanded_cases=expanded)
    if getattr(a, "section", None):
        out_sec = dict(id=single_id, section=a.section, body=records.section(obj["body"], a.section))
        if pinned_version is not None:
            out_sec["version"] = obj.get("version")
        if is_review_view:
            out_sec["view"] = "review"
        return out_sec
    if is_review_view:
        if kind in ("case", "suite"):
            out_rev = without_private(obj)
            out_rev.pop("versions", None)
            out_rev["view"] = "review"
            return out_rev
        raw_body = obj.get("body", "")
        out_rev = dict(
            id=obj["id"],
            kind="plan",
            view="review",
            title=obj.get("title", current_obj["title"]),
            version=obj.get("version", current_obj.get("version")),
            repos=current_obj.get("repos", []),
        )
        if not outline_only:
            out_rev["body"] = raw_body
        if obj.get("published"):
            out_rev["published"] = obj["published"]
        heads = records.markdown_headings(raw_body)
        if heads:
            out_rev["headings"] = heads
        return out_rev
    ref = obj.get("ref", obj["id"])
    if pinned_version is not None and kind != "plan":
        ref += "@" + str(pinned_version)
    refs = store.find(linked=ref, limit=50)
    if kind == "plan" and pinned_version is not None:
        seen_ids = {x["id"] for x in refs}
        for extra_ref in store.find(linked=f"{single_id}@{pinned_version}", limit=50):
            if extra_ref["id"] not in seen_ids:
                refs.append(extra_ref)
                seen_ids.add(extra_ref["id"])
    visible = without_private(obj)
    visible.pop("versions", None)
    if kind == "task":
        visible.pop("acceptance_digest", None)
        visible.pop("acceptance_ref", None)
    if kind == "plan" and pinned_version is not None:
        visible["current_status"] = current_obj["status"]
        visible["current_version"] = current_obj.get("version")
        visible["current_title"] = current_obj["title"]
        visible["rev"] = current_obj["rev"]
        visible["repos"] = current_obj.get("repos", [])
        visible["links"] = current_obj.get("links", [])
        if current_obj.get("reason") is not None:
            visible["reason"] = current_obj["reason"]
    if kind == "issue":
        obs = visible.get("observations", [])
        if getattr(a, "recent", None) is not None:
            require(a.recent > 0, "--recent 必须是正整数。")
            visible["observations_total"] = len(obs)
            visible["observations"] = obs[-a.recent:]
        elif not getattr(a, "all", False) and len(obs) > 5:
            visible["observations_total"] = len(obs)
            visible["observations_truncated"] = True
            visible["observations"] = obs[-5:]
    if kind == "plan":
        heads = records.markdown_headings(visible.get("body", ""))
        if heads:
            visible["headings"] = heads
        if outline_only:
            visible.pop("body", None)
            visible["outline"] = True
        plan_tasks = [registry.apply_view(x, store.work) for x in store.find("task", linked=single_id)]
        if plan_tasks:
            visible["dag_summary"] = dag.summarize_plan_dag(store, plan_tasks, work=store.work)
        open_fb = records.open_feedback_for(store, [single_id])
        if open_fb:
            visible["open_feedback"] = open_fb
    if kind == "task":
        dag.attach_task_fields(store, visible, current_obj)
    return dict(visible, referenced_by=[brief(x) for x in refs])


def execute(args, data, response, ws, probe_state=None, live_artifacts=None):
    probe_state = {} if probe_state is None else probe_state
    kind, action = args.group, args.action
    if kind == "init":
        out = bootstrap.init_work(ws, args, response["warnings"])
        response["work"] = out["work"]
        return out
    if kind == "demo":
        if args.setup:
            out = bootstrap.setup_demo(ws, args)
            response["work"] = out["work"]
            return out
        return bootstrap.run_demo_sandbox()
    if kind == "doctor" and not args.work and not ws.works and not ws.broken:
        return bootstrap.framework_doctor()
    if kind == "work":
        if action == "list":
            for bname, berr in sorted(ws.broken.items()):
                response["warnings"].append(f"跳过异常 Work {bname}：{berr}")
            return [dict(without_private(w), pack=w.get("pack") or "coding") for w in ws.works.values()]
        if action == "create":
            response["work"] = args.name
            return without_private(ws.change(args))
    work = ws.select(args)
    response["work"] = work["name"]
    repos = ws.repos(work)
    if kind == "work":
        if action == "rules":
            return ws.rules(work)
        if action == "show":
            out = dict(without_private(work), pack=work.get("pack") or "coding", repo_details=repos)
            all_res = ws.resources(work)
            if any(r.get("kind", "git") != "git" for r in all_res):
                out["resources"] = all_res
            manifest = ws.manifest(work["name"])
            if manifest.get("worktreeBaseDir"):
                out["worktreeBaseDir"] = manifest["worktreeBaseDir"]
            if getattr(args, "with_context", False):
                pr = ws.personal_rules()
                if pr["exists"]:
                    out["personal_rules"] = {k: pr[k] for k in ("path", "version", "body")}
                pkr = ws.pack_rules(work)
                if pkr["exists"]:
                    out["pack_rules"] = {k: pkr[k] for k in ("path", "version", "body")}
                rules = ws.rules(work)
                if rules["exists"]:
                    out["work_rules"] = {k: rules[k] for k in ("path", "version", "body")}
                work_skills = packs.discover_work_skills(work)
                if work_skills:
                    out["skills"] = work_skills
            return out
        if action == "archive":
            with opened(work, repos, response["warnings"], preview=True) as store:
                pending = [t["id"] for t in store.find("task") if t["status"] not in CLOSED]
                require(not pending, "Work 有未完成任务。", "INCOMPLETE", pending=pending)
        if action in ("archive", "restore"):
            return without_private(ws.change(args, work))
        return dict(without_private(work), pack=work.get("pack") or "coding")
    if kind == "repo":
        if action == "register":
            return without_private(ws.change(args, work))
        return repos if action == "list" else ws.repo(args.key, work)
    if kind == "resource":
        if action == "register":
            return without_private(ws.change(args, work))
        if action == "add":
            return ws.add_dir_resource(args, work)
        if action == "list":
            return ws.resources(work, kind=getattr(args, "kind", None))
        return ws.resource(args.key, work)
    if operations.handles(args):
        return operations.run(args, ws, work)
    if kind == "env":
        return ws.env(args, work)
    if kind == "context":
        context_view.validate_context_args(args, work)
    # 签收与预览都只从原件计算，不采信磁盘缓存中的判定。
    authoritative = args.dry_run or action in ("complete", "signoff", "check", "decide", "archive")
    with opened(work, repos, response["warnings"], authoritative, kind == "index",
                read_only=(not args.write and kind != "index")) as store:
        for ext in registry.cli_extensions():
            probe_fn = ext.get("probe")
            if probe_fn:
                pending = probe_fn(store, ws, args, kind, action, probe_state)
                if pending is not None:
                    return pending
        if kind == "task" and action == "advance" and getattr(args, "artifact", None):
            if getattr(args, "_artifact_snapshot", None) is None:
                task = registry.apply_view(store.get(args.id, "task"), work)
                require(task["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
                require(not args.candidate, "--artifact 与 --candidate 不能在同一条 advance 命令中同时指定。")
                return ArtifactProbe(work, ws.resources(work), task, list(args.artifact), "pin", False)
        if ((kind == "task" and action in ("complete", "signoff", "check", "context", "summary"))
                or (kind == "context" and getattr(args, "task", None) and getattr(args, "view", "default") != "review")):
            art_pending = artifact_probe(store, ws, args, live_artifacts,
                                         fast=(action in ("context", "summary") or kind == "context"))
            if art_pending:
                return art_pending
            store.live_artifacts = live_artifacts
        for ext in registry.cli_extensions():
            warn_fn = ext.get("dry_run_warning")
            if warn_fn:
                msg = warn_fn(store, work, args, kind, action)
                if msg:
                    response["warnings"].append(msg)
        if args.write:
            return records.change(store, ws, args, data)
        result = query(store, ws, args)
    return result


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "JSON 字段重复。")
    return obj


_GLOBALS_PARSER = Parser(add_help=False)
_GLOBALS_PARSER.add_argument("--work", action="append", default=[])
_GLOBALS_PARSER.add_argument("--json", action="store_true")


@functools.lru_cache(maxsize=16)
def _cached_parser(flags_key):
    return parser(flags_key)


def _normalize_help_argv(rest):
    if not rest:
        return rest
    if rest[0] == "help":
        return ["--help"] if len(rest) == 1 else [*rest[1:], "--help"]
    if len(rest) == 2 and rest[1] == "help" and rest[0] in (
        "work", "repo", "resource", "env", "gate", "worktree", "retro", "index", *FOLDERS,
    ):
        return [rest[0], "--help"]
    return rest


def arguments(argv):
    # 支持命令前后统一的全局选项；不把不认识的参数透传给下游。
    flags, rest = _GLOBALS_PARSER.parse_known_args(argv)
    require(len(flags.work) <= 1, "只能指定一个 Work。")
    rest = _normalize_help_argv(rest)
    tree_flags = ()
    if len(rest) >= 2 and rest[0] == "env" and rest[1] in ("start", "stop", "clear"):
        tree_flags = tuple(sorted(operations.tree_flags(Workspace().works.values())))
    a = _cached_parser(tree_flags).parse_args(rest, namespace=argparse.Namespace(action=None, write=False, dry_run=False))
    a.work = flags.work[0] if flags.work else None
    if getattr(a, "pr", None) is not None:
        a.pr = records.parse_pr(a.pr)
    if a.group == "task" and a.action == "create" and getattr(a, "type", None) is not None:
        registry.valid_identifier(a.type, "任务类型")
    if a.group == "task" and a.action == "advance" and getattr(a, "stage", None) is not None:
        registry.valid_identifier(a.stage, "阶段名")
    if a.group == "task" and a.action in ("resolve", "context"):
        if not any((a.id, a.task, a.branch, a.issue, a.query, a.repo, a.pr, a.commit)):
            a.task = os.getenv("WF_TASK")
        if a.commit is not None:
            evidence.label(a.commit, field="commit")
        require(not a.id or not a.task, "不能指定两个任务。")
    if a.group == "context" and a.task is None and a.resource is None and a.topic is None:
        env_task = os.getenv("WF_TASK")
        if env_task:
            if not a.work:
                a.task = env_task
            elif re.fullmatch("TASK-[a-f0-9]{12}", env_task):
                try:
                    if safe(ROOT / "work" / slug(a.work) / "tasks" / (env_task + ".md")).is_file():
                        a.task = env_task
                except Error:
                    pass
    if operations.bound(a):
        a.task = a.task or os.getenv("WF_TASK")
    data = {}
    if getattr(a, "input", None):
        raw = sys.stdin.buffer.read(131073)
        require(len(raw) <= 131072, "输入超过 128 KiB。")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
            require(isinstance(data, dict), "标准输入必须是 JSON 对象。")
            encode(data).encode()
        except (ValueError, RecursionError):
            raise Error("INVALID_INPUT", "需要合法的 UTF-8 JSON 对象。") from None
    return a, data


ArtifactProbe = namedtuple("ArtifactProbe", "work resources task files mode fast")


def artifact_probe(store, ws, args, live_artifacts=None, *, fast=False):
    if getattr(args, "repo", None):
        args.repo = ws.resource(args.repo, store.work)["alias"]
    task = records.resolve_task(store, args)
    if task["status"] in CLOSED or not task.get("artifacts"):
        return None
    if live_artifacts is not None and live_artifacts.get("_probe_key") == artifacts.probe_key(task):
        return None
    return ArtifactProbe(store.work, ws.resources(store.work), task, list(task["artifacts"]), "verify", fast)


def main():
    registry.ensure_extensions()
    result = dict(api_version=1, ok=False, work=None, dry_run=False, result=None, warnings=[], error=None)
    code = 0
    args = None
    ws = None
    started = time.perf_counter()
    try:
        args, data = arguments(sys.argv[1:])
        result["dry_run"] = args.dry_run
        if operations.handles(args) or (args.group == "demo" and not args.setup):
            ws = Workspace()
            out = execute(args, data, result, ws)
        else:
            probe_state = {}
            valid_artifacts = None
            out = None
            probed = False
            for _ in range(5):
                probed = False
                with locked():
                    ws = Workspace()
                    out = execute(args, data, result, ws, probe_state, valid_artifacts)
                if isinstance(out, ArtifactProbe) and out.mode == "pin":
                    args._artifact_snapshot = artifacts.hash_artifacts(out.work, out.resources, out.files)
                    probed = True
                    continue
                if isinstance(out, ArtifactProbe) and out.mode == "verify":
                    valid_artifacts = artifacts.verify_artifacts(out.work, out.resources, out.task, fast=out.fast)
                    probed = True
                    continue
                ext_handled = False
                for ext in registry.cli_extensions():
                    runner = ext.get("run_probe")
                    if runner and runner(out, ws, args, probe_state):
                        ext_handled = True
                        probed = True
                        break
                if ext_handled:
                    continue
                break
            require(not probed, "并发状态持续变化，请重试。", "CONFLICT")
            # 项目自检仅用已选定的工作空间快照，外部调用不持有记录写锁。
            if args.group == "doctor" and (args.local or args.strict) and result["work"]:
                out["project"] = operations.run(args, ws, ws.works[result["work"]])
        review_warn = getattr(args, "_review_warning", None)
        if review_warn and review_warn not in result["warnings"]:
            result["warnings"].append(review_warn)
        result.update(result=out, ok=True)
        if args.group == "task" and args.action == "check" and not out["ready"]:
            raise Error("INCOMPLETE", "任务仍有缺口。")
        if (args.group == "verify" and args.write and not args.dry_run and
                out["status"] in ("fail", "error", "unknown")):
            raise Error("INCOMPLETE", "摘要已记录，验收未通过或信息不足。")
    except Error as e:
        result.update(ok=False, error=dict(code=e.code, message=str(e), **e.details))
        code = {"INCOMPLETE": 4, "CONFLICT": 3, "UNAVAILABLE": 5}.get(e.code, 2)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        result.update(ok=False, error=dict(code="INVALID_DATA", message="配置、输入字段或存储异常，请检查必需字段与数据版本。"))
        code = 5
    try:
        wobj = ws.works.get(result["work"]) if ws and result.get("work") else None
        pack = (wobj.get("pack") or "coding") if isinstance(wobj, dict) else None
        telemetry.record_telemetry(args, result, int((time.perf_counter() - started) * 1000), pack=pack)
    except Exception:
        pass
    print(encode(result))
    return code
