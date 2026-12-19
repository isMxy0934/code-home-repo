"""固定的命令契约。参数错误、业务拒绝和存储错误都返回同一个 JSON 信封。"""
import argparse
import fcntl
import json
import os
import sqlite3
import sys
import time
from collections import namedtuple
from datetime import datetime, timezone

from . import bootstrap, evidence, records, operations, levels
from .core import (CLOSED, FOLDERS, ROOT, Error, brief, encode, locked, now, require, text, without_private)
from .store import opened
from .workspace import Workspace


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise Error("INVALID_INPUT", "参数错误，请使用对应命令的 --help 查看用法。")


def parser(tree_flags=()):
    p = Parser(prog="wf", description="Home Repo 工作流。默认输出 JSON，--work 和 --json 可放在命令前后。")
    p.add_argument("--work", help="Work 短名，也可以使用 WF_WORK")
    p.add_argument("--json", action="store_true", help="输出版本化 JSON（默认）")
    groups = p.add_subparsers(dest="group", required=True)

    def group(name, help_text):
        return groups.add_parser(name, help=help_text).add_subparsers(dest="action", required=True)

    def command(sub, name, desc, *, write=False, revision=False, payload=None):
        q = sub.add_parser(name, help=desc, description=desc)
        q.set_defaults(write=write or revision)
        if write or revision:
            q.add_argument("--dry-run", action="store_true", help="预览，不写主文件或磁盘索引")
            q.add_argument("--key", help="幂等请求键")
        if revision:
            q.add_argument("id")
            q.add_argument("--rev", type=int, required=True, help="当前修订号")
        if payload:
            q.add_argument("--input", choices=["-"], help="标准输入 JSON，" + payload)
        return q

    def filters(q):
        q.add_argument("--query", "-q")
        q.add_argument("--repo")
        q.add_argument("--status")
        q.add_argument("--limit", type=int, default=30)
        q.add_argument("--offset", type=int, default=0)

    w = group("work", "创建、选择和归档工作空间")
    command(w, "list", "列出 Work")
    command(w, "resolve", "解析当前 Work")
    command(w, "show", "查看 Work").add_argument("name", nargs="?")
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
    r = group("repo", "解析当前 Work 的仓库")
    command(r, "list", "列出已关联仓库")
    command(r, "resolve", "按别名或完整名称定位").add_argument("key")
    q = command(r, "register", "将仓库清单中的仓库关联到 Work，不克隆或变更权限")
    q.add_argument("key")
    q.add_argument("--rev", required=True, type=int)
    q.add_argument("--dry-run", action="store_true")
    env = group("env", "环境说明和固定本地操作")
    command(env, "list", "列出环境能力")
    q = command(env, "show", "查看 guide 或指定仓库的 logs、功能验证地图")
    q.add_argument("key")
    q.add_argument("--topic", default="logs")
    operations.register(groups, group, env, tree_flags)
    q = groups.add_parser("init", help="初始化新的工作空间（Work，按公司/业务域/副业命名，统一管理多个协同仓库）")
    q.add_argument("name", nargs="?", help="工作空间名称（必填，如公司名、产品域或副业名，例如 acme / side-lab）")
    q.add_argument("--repo-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 接入本机主力开发仓（active），可重复指定多个协同仓库")
    q.add_argument("--ref-path", action="append", default=[], metavar="[ALIAS=]PATH",
                   help="向该 Work 接入本机只读参考仓（reference），可重复指定")
    q.add_argument("--worktree-dir", metavar="PATH", help="自定义 worktreeBaseDir 绝对路径")
    q.add_argument("--dry-run", action="store_true", help="预览将生成的配置，不写盘")
    q = groups.add_parser("demo", help="在隔离沙盒中体验多仓工作空间闭环，或用 --setup 落地可交互示例 Work")
    q.add_argument("--setup", action="store_true", help="将脱敏示例写入 work/demo（或 --work 指定名）")
    q.add_argument("--dry-run", action="store_true", help="配合 --setup 预览将写入的文件")
    q = groups.add_parser("doctor", help="离线检查当前 Work 的关联和本地能力")
    q.add_argument("--local", action="store_true")
    q.add_argument("--strict", action="store_true")
    q = groups.add_parser("dashboard", help="汇总进行中的任务、遗留问题、计划、想法与陈旧项")
    q.add_argument("--stale-days", type=int, default=7, help="超过指定天数未更新则列入 stale 提示（默认 7 天）")
    q = groups.add_parser("search", help="搜索当前 Work")
    filters(q)
    q.add_argument("--kind", choices=sorted(FOLDERS))
    command(group("index", "本地索引"), "rebuild", "从文件重建索引")
    for kind in FOLDERS:
        sub = group(kind, dict(task="任务", issue="问题", plan="方案", case="用例",
                               suite="套件", verify="验收摘要", idea="想法", feedback="工作流反馈")[kind])
        filters(command(sub, "list", "按仓库、状态、关键词分页查询"))
        q = command(sub, "show", "查看记录与反向关联")
        q.add_argument("id")
        if kind in ("plan", "case", "suite"):
            q.add_argument("--version", type=int)
        if kind == "plan":
            q.add_argument("--section")
        if kind == "issue":
            q.add_argument("--recent", type=int, help="仅返回最近 N 条 observations（默认全部）")
        if kind == "suite":
            q.add_argument("--expand", action="store_true", help="展开固定版本套件中的全部用例步骤与判据")
            continue
        if kind == "verify":
            q = command(sub, "compare", "同一口径下比较两条记录")
            q.add_argument("left")
            q.add_argument("right")
            for action in ("run", "record"):
                q = command(sub, action, "离线聚合样本回测" if action == "run" else "登记脱敏摘要",
                            write=True, payload="仅允许 samples、summary、window" if action == "record" else None)
                q.add_argument("--task")
                q.add_argument("--env", choices=evidence.ENVIRONMENTS)
                q.add_argument("--candidate")
                q.add_argument("--baseline")
                q.add_argument("--case", action="append", default=[])
                q.add_argument("--suite")
                q.add_argument("--config", default="default")
                q.add_argument("--supersedes")
                if action == "record":
                    q.add_argument("--observation", action="store_true", help="允许无 Task 的例行观测")
                else:
                    q.add_argument("--dataset", required=True, help="已审核的离线数据集 ID")
            continue
        payload = "body 和 rules（功能检查指定 runner=checklist-v1，比例检查提供 metric、min_samples、max_rate 或 max_errors、snapshot、可选 hours）" if kind == "case" else "body"
        q = command(sub, "record" if kind in ("issue", "feedback") else "create", "新建记录", write=True, payload=payload)
        q.add_argument("--repo", action="append", default=[])
        q.add_argument("--title", required=True)
        q.add_argument("--link", action="append", default=[])
        if kind in ("idea", "feedback"):
            command(sub, "archive", "归档记录", revision=True).add_argument("--reason", required=True)
            if kind == "idea":
                command(sub, "promote", "标记已转为方案", revision=True).add_argument("--plan", required=True)
        if kind == "task":
            q.add_argument("--suite", action="append", default=[], help="展开固定版本套件，允许重复指定")
            q.add_argument("--type", choices=["review", "investigation", "delivery", "replay"], default="delivery")
            q.add_argument("--env", choices=evidence.ENVIRONMENTS, default="local")
            q.add_argument("--candidate")
            q.add_argument("--acceptance", help="验收条件，轻量改动可使用默认代码审查与门禁要求")
            q.add_argument("--level", choices=levels.LEVELS, help="未指定时按风险判断")
            q.add_argument("--risk", choices=levels.RISKS, action="append", default=[])
            q.add_argument("--branch")
            q.add_argument("--pr", type=int)
            q.add_argument("--next")
            for action in ("context", "resolve"):
                q = command(sub, action, "按任务 ID 或条件定位，不自动新建")
                q.add_argument("id", nargs="?")
                q.add_argument("--task")
                q.add_argument("--pr", type=int)
                q.add_argument("--commit")
                for key in ("branch", "repo", "query", "issue"):
                    q.add_argument("--" + key)
            command(sub, "check", "返回逐项缺口，未就绪时退出码 4").add_argument("id")
            command(sub, "complete", "检查通过后完成", revision=True).add_argument("--review", choices=["pass"], help="本次审查无阻塞")
            command(sub, "cancel", "保留取消决定", revision=True).add_argument("--reason", required=True)
            q = command(sub, "link", "追加关联或固定版本套件", revision=True)
            q.add_argument("--link", action="append", default=[])
            q.add_argument("--suite", action="append", default=[], help="追加固定版本套件")
            q = command(sub, "advance", "更新阶段、下一步、阻塞、验收或结论", revision=True)
            q.add_argument("--stage", choices=sorted(records.STAGES))
            q.add_argument("--level", choices=levels.LEVELS)
            q.add_argument("--risk", choices=levels.RISKS, action="append", default=[])
            q.add_argument("--reason", help="人工降级依据")
            q.add_argument("--review", choices=["pass", "blocked"], help="绑定当前各仓版本与基线的代码审查结论")
            q.add_argument("--tree", action="append", default=[], metavar="[ALIAS=]PATH",
                           help="配合 --review 指定已提交的工作树（跨仓传 ALIAS=PATH），允许先审后测")
            q.add_argument("--env", choices=evidence.ENVIRONMENTS, help="切换验收环境，旧证据失效")
            q.add_argument("--add-repo", action="append", default=[], help="追加本 Work 的仓库")
            q.add_argument("--case", action="append", default=[], help="替换验收范围，保留未变更用例的证据")
            q.add_argument("--suite", action="append", default=[], help="和 --case 一起指定完整的新验收范围")
            q.add_argument("--pr", type=int)
            q.add_argument("--deployed-at", help="实际部署时间（带时区 ISO 8601），用于观察阶段解耦开发工作树")
            q.add_argument("--deploy-version", help="实际部署版本或合并 SHA，默认等于受测候选版本")
            q.add_argument("--deploy-source", help="可核验的部署来源标识（如 PR/CI 构建号）")
            q.add_argument("--deploy-note", help="部署版本与受测版本不一致时的对应依据说明")
            for key in ("candidate", "decision", "acceptance", "conclusion", "branch", "blocker", "next"):
                q.add_argument("--" + key)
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
    if action == "rebuild":
        return dict(records=store.db.execute("SELECT count(*) FROM docs").fetchone()[0], fts5=store.fts)
    if kind == "dashboard":
        require(a.stale_days > 0, "--stale-days 必须是正整数。")
        ref = datetime.now(timezone.utc)
        result, stale_items = {}, []
        for name in ("task", "issue", "plan", "idea"):
            rows = [brief(levels.view(x)) for x in store.find(name) if x["status"] not in CLOSED | {"reference", "deferred"}]
            result[name] = dict(count=len(rows), items=rows[:20])
            for row in rows:
                age = _age_days(row.get("updated"), ref)
                if age is not None and age >= a.stale_days:
                    stale_items.append(dict(row, stale_days=age))
        stale_items.sort(key=lambda item: (-item["stale_days"], item["id"]))
        result["stale"] = dict(threshold_days=a.stale_days, count=len(stale_items), items=stale_items[:20])
        return result
    if action == "list" or kind == "search":
        require(0 < a.limit <= 100 and 0 <= a.offset < 2**63, "分页范围无效。")
        repo = ws.repo(a.repo, store.work)["alias"] if a.repo else None
        rows = store.find(a.kind if kind == "search" else kind, status=a.status, repo=repo,
                          query=text(a.query) if a.query else None, limit=a.limit + 1, offset=a.offset)
        return dict(items=[brief(levels.view(x)) for x in rows[:a.limit]],
                    next_offset=a.offset + a.limit if len(rows) > a.limit else None)
    if kind == "doctor":
        levels.paths(store.work, None)
        broken = []
        for src, dst in store.db.execute("SELECT src,dst FROM edges WHERE dst NOT IN (SELECT uid FROM docs)"):
            broken.append([src, dst])
        require(not broken, "存在无法解析的关联。", "INVALID_DATA", missing=broken)
        return dict(work=store.work["name"], repos=store.work["repos"], fts5=store.fts,
                    records=store.db.execute("SELECT count(*) FROM docs").fetchone()[0],
                    isolation="local-unenforced", runners=list(evidence.RUNNERS))
    if action in ("context", "resolve"):
        if a.repo:
            a.repo = ws.repo(a.repo, store.work)["alias"]
        task = levels.view(records.resolve_task(store, a))
        if action == "context":
            ctx = records.context(store, task)
            manifest = ws.manifest(store.work["name"])
            if manifest.get("worktreeBaseDir"):
                ctx["worktreeBaseDir"] = manifest["worktreeBaseDir"]
            ctx["repo_details"] = [ws.repo(alias, store.work) for alias in task["repos"]]
            rules = ws.rules(store.work)
            if rules["exists"]:
                ctx["work_rules"] = {k: rules[k] for k in ("path", "version", "body")}
            return ctx
        return brief(task)
    if action == "compare":
        return evidence.compare(store.get(a.left, kind), store.get(a.right, kind))
    if action == "recommend":
        task = store.get(a.task, "task")
        tags = set(a.tag)
        return [brief(x) for x in store.find(kind, status="published")
                if set(x["repos"]).issubset(task["repos"])
                and (not tags or tags & set(x["tags"]))]
    obj = levels.view(store.get(a.id, kind))
    if action == "check":
        return evidence.check(store, obj)
    if action == "history":
        return obj["observations"]
    if action == "validate":
        require(obj["body"], "缺少用例说明。")
        return dict(valid=True, rules=evidence.rules(obj["rules"]))
    if getattr(a, "version", None) is not None:
        obj = dict(id=a.id, kind=kind, **evidence.pinned(store, a.id + "@" + str(a.version), kind))
    if kind == "suite" and getattr(a, "expand", False):
        ver = a.version if a.version is not None else obj["version"]
        pinned_suite = evidence.pinned(store, f"{a.id}@{ver}", "suite")
        expanded = []
        for cref in pinned_suite["cases"]:
            cid, _, cver = cref.partition("@")
            case_doc = store.get(cid, "case")
            snap = evidence.pinned(store, cref, "case")
            expanded.append(dict(
                ref=cref, id=cid, version=int(cver), title=snap["title"], repos=case_doc["repos"],
                tags=snap.get("tags", []), rules=snap["rules"], body=snap["body"],
                links=case_doc.get("links", []), published=snap.get("published"),
            ))
        obj = dict(obj, version=ver, cases=pinned_suite["cases"], expanded_cases=expanded)
    if getattr(a, "section", None):
        return dict(id=a.id, section=a.section, body=records.section(obj["body"], a.section))
    ref = obj.get("ref", obj["id"])
    if getattr(a, "version", None) is not None:
        ref += "@" + str(a.version)
    refs = store.find(linked=ref, limit=50)
    visible = without_private(obj)
    visible.pop("versions", None)
    if kind == "issue" and getattr(a, "recent", None) is not None:
        require(a.recent > 0, "--recent 必须是正整数。")
        obs = visible.get("observations", [])
        visible["observations_total"] = len(obs)
        visible["observations"] = obs[-a.recent:]
    return dict(visible, referenced_by=[brief(x) for x in refs])


def execute(args, data, response, ws, live_gates=None):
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
            return list(ws.works.values())
        if action == "create":
            response["work"] = args.name
            return ws.change(args)
    work = ws.select(args)
    response["work"] = work["name"]
    repos = ws.repos(work)
    if kind == "work":
        if action == "rules":
            return ws.rules(work)
        if action == "show":
            out = dict(work, repo_details=repos)
            manifest = ws.manifest(work["name"])
            if manifest.get("worktreeBaseDir"):
                out["worktreeBaseDir"] = manifest["worktreeBaseDir"]
            rules = ws.rules(work)
            if rules["exists"]:
                out["work_rules"] = {k: rules[k] for k in ("path", "version", "body")}
            return out
        if action == "archive":
            with opened(work, repos, response["warnings"], preview=True) as store:
                pending = [t["id"] for t in store.find("task") if t["status"] not in CLOSED]
                require(not pending, "Work 有未完成任务。", "INCOMPLETE", pending=pending)
        if action in ("archive", "restore"):
            return ws.change(args, work)
        return work
    if kind == "repo":
        if action == "register":
            return ws.change(args, work)
        return repos if action == "list" else ws.repo(args.key, work)
    if operations.handles(args):
        return operations.run(args, ws, work)
    if kind == "env":
        return ws.env(args, work)
    # 签收与预览都只从原件计算，不采信磁盘缓存中的判定。
    authoritative = args.dry_run or action in ("complete", "check", "decide", "archive")
    with opened(work, repos, response["warnings"], authoritative, kind == "index") as store:
        if kind == "task" and action == "advance" and getattr(args, "tree", None):
            require(args.review is not None, "--tree 仅在配合 --review 登记代码审查时使用。")
            if getattr(args, "_review_snapshot", None) is None:
                task = levels.view(store.get(args.id, "task"))
                require(task["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
                require(task["type"] == "delivery", "只有交付任务记录代码审查结论。", "INCOMPLETE")
                if args.add_repo:
                    added = [ws.repo(r, work)["alias"] for r in args.add_repo]
                    task = dict(task, repos=list(dict.fromkeys(task["repos"] + added)))
                return ReviewProbe(work, task, list(args.tree))
        deploy_probe = (kind == "task" and action == "advance" and
                        any(getattr(args, k, None) is not None for k in ("deployed_at", "deploy_version", "deploy_source", "deploy_note")))
        if ((kind == "task" and action in ("complete", "check", "context")) or deploy_probe) and not args.dry_run:
            if live_gates is None:
                pending = gate_probe(store, ws, args)
                if pending:
                    return pending
            else:
                store.live_gates = live_gates
        if args.dry_run and (action == "complete" or deploy_probe):
            store.live_gates = None
            response["warnings"].append("预览只核对已保存的凭据，实际操作时会重新核验工作树。")
        if args.write:
            return records.change(store, ws, args, data)
        result = query(store, ws, args)
    return result


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "JSON 字段重复。")
    return obj


def arguments(argv):
    # 支持命令前后统一的全局选项；不把不认识的参数透传给下游。
    globals_ = Parser(add_help=False)
    globals_.add_argument("--work", action="append", default=[])
    globals_.add_argument("--json", action="store_true")
    flags, rest = globals_.parse_known_args(argv)
    require(len(flags.work) <= 1, "只能指定一个 Work。")
    tree_flags = ()
    if len(rest) >= 2 and rest[0] == "env" and rest[1] in ("start", "stop", "clear"):
        tree_flags = operations.tree_flags(Workspace().works.values())
    a = parser(tree_flags).parse_args(rest, namespace=argparse.Namespace(action=None, write=False, dry_run=False))
    a.work = flags.work[0] if flags.work else None
    if getattr(a, "pr", None) is not None:
        require(a.pr > 0, "PR 编号必须是正整数。")
    if a.group == "task" and a.action in ("resolve", "context"):
        if not any((a.id, a.task, a.branch, a.issue, a.query, a.repo, a.pr, a.commit)):
            a.task = os.getenv("WF_TASK")
        if a.commit is not None:
            evidence.label(a.commit)
        require(not a.id or not a.task, "不能指定两个任务。")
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


GateProbe = namedtuple("GateProbe", "work task runs")
ReviewProbe = namedtuple("ReviewProbe", "work task trees")


def gate_probe(store, ws, args):
    from . import delivery
    if getattr(args, "repo", None):
        args.repo = ws.repo(args.repo, store.work)["alias"]
    task = records.resolve_task(store, args)
    if task["status"] in CLOSED or not task.get("gates") or delivery.has_verified_deployment(store, task):
        return None
    runs = []
    for alias, key in task["gates"].items():
        try:
            runs.append((alias, store.get(key, "verify")))
        except Error:
            continue  # 缺少摘要时由最终检查列出 stale_gate。
    return GateProbe(store.work, task, runs)


def _sanitize_gaps(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, str) or not item:
            continue
        # 去掉仓库名或 CASE/Task ID 前缀，仅保留固定缺口类别名
        kind = item.rsplit(":", 1)[-1]
        if kind and all(c.isalnum() or c == "_" for c in kind):
            out.append(kind)
    return sorted(set(out))


def _record_telemetry(args, result, duration_ms):
    """静默记录脱敏的执行信号供 wf retro stats 统计，绝不阻塞主命令。"""
    if args is None or args.dry_run or args.group == "retro":
        return
    cmd = f"{args.group} {args.action}".strip() if args.action else args.group
    ok = bool(result.get("ok"))
    is_gate_run = args.group == "gate" and args.action == "run"
    is_task_complete = args.group == "task" and args.action == "complete"
    if ok and not (is_gate_run or is_task_complete):
        return
    event = dict(at=now(), work=result.get("work"), cmd=cmd, ok=ok, duration_ms=duration_ms)
    if not ok:
        err = result.get("error") or {}
        event["error"] = err.get("code") or "UNKNOWN"
        raw_gaps = err.get("gaps")
        if raw_gaps is None and isinstance(result.get("result"), dict):
            raw_gaps = result["result"].get("gaps")
        gaps = _sanitize_gaps(raw_gaps)
        if gaps:
            event["gaps"] = gaps
    if is_gate_run and getattr(args, "alias", None):
        event["repo"] = args.alias
    if ok and is_task_complete and isinstance(result.get("result"), dict):
        doc = result["result"]
        if doc.get("level"):
            event["level"] = doc["level"]
        if doc.get("type"):
            event["task_type"] = doc["type"]
        if isinstance(doc.get("rev"), int):
            event["rev"] = doc["rev"]
    local_dir = ROOT / ".local"
    retro_dir = local_dir / "retro"
    path = retro_dir / "events.jsonl"
    lock_path = retro_dir / "events.lock"
    for p in (local_dir, retro_dir, path, lock_path):
        if p.is_symlink():
            return
    retro_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.stat().st_nlink != 1:
        return
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(encode(event) + "\n")


def main():
    result = dict(api_version=1, ok=False, work=None, dry_run=False, result=None, warnings=[], error=None)
    code = 0
    args = None
    started = time.perf_counter()
    try:
        args, data = arguments(sys.argv[1:])
        result["dry_run"] = args.dry_run
        if operations.handles(args) or (args.group == "demo" and not args.setup):
            out = execute(args, data, result, Workspace())
        else:
            with locked():
                ws = Workspace()
                out = execute(args, data, result, ws)
            if isinstance(out, ReviewProbe):
                from .delivery import review_snapshot
                args._review_snapshot = review_snapshot(out.work, ws, out.task, out.trees)
                with locked():
                    out = execute(args, data, result, Workspace())
            if isinstance(out, GateProbe):
                # 仅活动门禁需要外部 Git。释放锁后核验，再按当前版本和不可变摘要 ID 判定。
                from .delivery import live_checks
                valid = live_checks(*out)
                with locked():
                    out = execute(args, data, result, Workspace(), valid)
            # 项目自检仅用已选定的工作空间快照，外部 Git 调用不持有记录写锁。
            if args.group == "doctor" and (args.local or args.strict) and result["work"]:
                out["project"] = operations.run(args, ws, ws.works[result["work"]])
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
        _record_telemetry(args, result, int((time.perf_counter() - started) * 1000))
    except Exception:
        pass
    print(encode(result))
    return code
