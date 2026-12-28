"""业务写入只发布一个对象。关联从发起方记录，反向引用通过索引查询。"""
import json
import re
from copy import deepcopy
from uuid import uuid4

from . import dag, evidence, registry
from .core import (CLOSED, ROOT, Error, brief, digest, expected, fields, lines, now, publish, read,
                   require, safe, text, without_private)


PREFIX = {"task": "TASK", "issue": "ISS", "plan": "PLAN", "case": "CASE",
          "verify": "VER", "idea": "IDEA", "feedback": "FB"}
_PR_INT_RE = re.compile(r"^[1-9][0-9]*$")
_PR_QUALIFIED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}#[1-9][0-9]*$")


def parse_pr(raw):
    """解析单个或跨仓多 PR（正整数如 1526，或 repo#num / org/repo#num，支持逗号分隔与重复传入）。"""
    if raw is None:
        return None
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    tokens = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool):
            require(item > 0, f"PR 编号必须是正整数（收到 {item!r}）。")
            tokens.append(str(item))
            continue
        require(isinstance(item, str), f"PR 格式无效（收到 {item!r}）：请传正整数（如 1526）或 repo#num（如 backend#1526）。")
        parts = [p.strip() for p in item.split(",")]
        require(parts and all(parts),
                f"PR 格式无效（收到 {item!r}）：请传正整数（如 1526）或跨仓格式 repo#num（如 backend#1526），多个用逗号分隔或重复传 --pr。")
        for tok in parts:
            require(
                bool(_PR_INT_RE.fullmatch(tok) or _PR_QUALIFIED_RE.fullmatch(tok)),
                f"PR 格式无效（收到 {tok!r}）：请传正整数（如 1526）或跨仓格式 repo#num（如 backend#1526 / org/repo#1526），多个可用逗号分隔或重复传 --pr。",
            )
            tokens.append(tok)
    dedup = list(dict.fromkeys(tokens))
    require(dedup, "PR 不能为空：请传正整数（如 1526）或跨仓格式 repo#num（如 backend#1526）。")
    if len(dedup) == 1:
        return int(dedup[0]) if _PR_INT_RE.fullmatch(dedup[0]) else dedup[0]
    return dedup


def pr_matches(stored_pr, query_pr):
    if query_pr is None:
        return True
    if stored_pr is None:
        return False
    stored_list = stored_pr if isinstance(stored_pr, list) else [stored_pr]
    query_list = query_pr if isinstance(query_pr, list) else [query_pr]
    stored_strs = [str(x) for x in stored_list]
    for q in query_list:
        qs = str(q)
        if qs in stored_strs:
            continue
        if _PR_INT_RE.fullmatch(qs) and any(s.endswith("#" + qs) for s in stored_strs):
            continue
        return False
    return True


def format_pr(stored_pr):
    if stored_pr is None:
        return "无"
    if isinstance(stored_pr, list):
        return ", ".join(f"`#{x}`" if isinstance(x, int) or _PR_INT_RE.fullmatch(str(x)) else f"`{x}`" for x in stored_pr) or "无"
    s = str(stored_pr)
    return f"`#{s}`" if _PR_INT_RE.fullmatch(s) else f"`{s}`"


def references(store, refs):
    linked = []
    for ref in lines(refs):
        if "@" in ref:
            evidence.pinned(store, ref)
            require(store.get(ref.split("@")[0])["status"] != "retired",
                    "已停用用例不能用于新关联。", "INVALID_STATE")
            linked.append(ref)
        else:
            obj = store.get(ref)
            require(obj["kind"] not in ("case", "suite"), "用例必须固定版本。")
            require(obj["status"] not in ("archived", "resolved", "cancelled", "dropped") or
                    obj["kind"] not in ("plan", "issue"), "已结束的事项不能新建关联。", "INVALID_STATE")
            linked.append(obj["id"])
    return list(dict.fromkeys(linked))


def _iter_markdown_lines(body):
    """逐行扫描 Markdown 并标记围栏代码块（``` / ~~~），供目录与章节解析共用。"""
    fence = None
    offset = 0
    for raw_line in (body or "").splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        stripped = line.lstrip()
        m_fence = re.match(r"^(`{3,}|~{3,})", stripped)
        is_fence_line = False
        if m_fence:
            marker = m_fence.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
                is_fence_line = True
            elif stripped.startswith(fence[0] * fence[1]) and stripped.strip(fence[0]).strip() == "":
                fence = None
                is_fence_line = True
        yield offset, offset + len(raw_line), line, (is_fence_line or fence is not None)
        offset += len(raw_line)


def markdown_headings(body, limit=30):
    """提取二级标题目录（跳过围栏代码块与空白标题），便于按需阅读。"""
    headings = []
    for _, _, line, in_fence in _iter_markdown_lines(body):
        if in_fence:
            continue
        m_head = re.match(r"^##[ \t]+(.+?)[ \t]*$", line)
        if m_head:
            title = m_head.group(1).strip()
            if title:
                headings.append(title)
                if len(headings) >= limit:
                    break
    return headings


def section(body, name, replacement=None):
    target = text(name).casefold()
    start_body = None
    end_body = len(body or "")
    for line_start, line_end, line, in_fence in _iter_markdown_lines(body):
        if in_fence:
            continue
        if start_body is None:
            m_head = re.match(r"^##[ \t]+(.+?)[ \t]*$", line)
            if m_head and m_head.group(1).strip().casefold() == target:
                start_body = line_end
        elif re.match(r"^#{1,2} ", line):
            end_body = line_start
            break
    require(start_body is not None, "章节不存在。", "NOT_FOUND")
    if replacement is None:
        return (body or "")[start_body:end_body].strip()
    return (body or "")[:start_body] + replacement.strip() + "\n\n" + (body or "")[end_body:]


PLAN_BODY_WARN_BYTES = 24000
PLAN_REVISE_WARN_VERSION = 4


def plan_repos_compatible(plan_repos, task_repos):
    """允许单仓/子集仓分期 Task 关联包含它的多仓总 Plan，同时保持无关仓库拦截。"""
    if not plan_repos:
        return True
    if not task_repos:
        return False
    pset, tset = set(plan_repos), set(task_repos)
    return pset.issubset(tset) or tset.issubset(pset)


def _warn_if_plan_bloated(store, doc):
    body = doc.get("body") or ""
    body_bytes = len(body.encode("utf-8"))
    ver = int(doc.get("version") or 0)
    if body_bytes > PLAN_BODY_WARN_BYTES or ver >= PLAN_REVISE_WARN_VERSION:
        msg = (
            f"方案正文体积（{body_bytes // 1024}KB）或修订版本数（v{ver}）偏高，"
            "请核对威胁边界与切片粒度，避免在 V1 叠加低 ROI 的过度防御设计。"
        )
        if msg not in store.warnings:
            store.warnings.append(msg)


def bind_task(store, doc, refs, suites, *, replace=False):
    """保存套件来源与固定版本清单。验收范围只影响签收，不重置未变用例的证据。"""
    new = references(store, refs)
    if replace:
        require(all("@" in ref for ref in new), "需要固定用例版本。")
    sources = lines(suites)
    for source in sources:
        new.extend(references(store, evidence.pinned(store, source, "suite")["cases"]))
    for ref in set(new):
        obj = store.get(ref.partition("@")[0])
        require(obj["kind"] in ("plan", "issue", "case", "idea"), "任务关联类型无效。")
        if obj["kind"] == "case":
            require(set(obj["repos"]).issubset(doc["repos"]), "用例超出任务的仓库范围。")
        elif obj["kind"] == "plan":
            require(plan_repos_compatible(obj["repos"], doc["repos"]), "方案超出任务的仓库范围。")
    prior = doc.get("suites", [])
    sources = list(dict.fromkeys(([] if replace else prior) + sources))
    cases = list(dict.fromkeys(([] if replace else doc["cases"]) + [r for r in new if "@" in r]))
    if "id" in doc and (set(cases) != set(doc["cases"]) or set(sources) != set(prior)):
        doc["scope_rev"] = doc.get("scope_rev", 0) + 1
    keep = [ref for ref in doc["links"] if not replace or "@" not in ref]
    doc["links"] = list(dict.fromkeys(keep + new + sources))
    doc["cases"] = cases
    if sources or prior:
        doc["suites"] = sources


def extend_repos(store, doc, aliases):
    added = [alias for alias in dict.fromkeys(aliases) if alias not in doc["repos"]]
    if not added:
        return
    spec = registry.task_type_for(doc, store.work)
    registry.run_extend_repos_hooks(store, doc, added, spec)
    if doc.get("branch"):
        for alias in doc["repos"]:
            doc.setdefault("branches", {}).setdefault(alias, doc["branch"])
        doc["branch"] = None
    doc["repos"].extend(added)
    doc["scope_rev"] = doc.get("scope_rev", 0) + 1


def _update_task_depends_on(store, doc, wf, add_deps, rm_deps):
    require(not (set(add_deps) & set(rm_deps)), "同一条 link 命令不能同时添加和移除相同依赖。")
    cur = list(doc.get("depends_on") or ())
    if rm_deps:
        for dep_id in rm_deps:
            require(dep_id in cur, f"任务当前未依赖 {dep_id}。", "NOT_FOUND")
        if wf.autonomy.mode == "closed-loop":
            for dep_id in rm_deps:
                try:
                    dep_doc = store.get(dep_id, "task")
                except Error:
                    continue
                if dep_doc["status"] != "cancelled":
                    raise Error(
                        "FORBIDDEN",
                        f"closed-loop 自治模式禁止自动解除正常上游依赖 {dep_id}（status={dep_doc['status']}）；请由人工或切换 supervised 模式解除。",
                        reason="CLOSED_LOOP_UNLINK_FORBIDDEN",
                        dependency=dep_id,
                        dependency_status=dep_doc["status"],
                    )
    rm_set = set(rm_deps)
    merged = [d for d in cur if d not in rm_set]
    for d in add_deps:
        if d not in merged:
            merged.append(d)
    if add_deps:
        merged = dag.validate_depends_on(store, doc["id"], merged, existing=set(cur))
    if merged:
        doc["depends_on"] = merged
    else:
        doc.pop("depends_on", None)


def edit_task(store, doc, a):
    if a.action == "deliver":
        if doc["status"] == "cancelled":
            raise Error("READ_ONLY", "已取消任务不可补充交付事实。")
        require(doc["status"] == "done", "仅已完成（done）任务可通过 deliver 追加事后交付事实，活跃任务请使用 task advance。", "INVALID_STATE")
        has_pr = getattr(a, "pr", None) is not None
        has_conc = getattr(a, "conclusion", None) is not None
        has_note = getattr(a, "note", None) is not None
        require(has_pr or has_conc or has_note, "deliver 至少需要 --pr、--conclusion 或 --note 之一。")
        if has_pr:
            doc["pr"] = a.pr
        if has_conc:
            doc["conclusion"] = text(a.conclusion, 2048)
        if has_note:
            doc.setdefault("delivery_notes", []).append(dict(at=now(), note=text(a.note, 2048)))
        return
    require(doc["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
    if a.action == "cancel":
        doc.update(status="cancelled", reason=text(a.reason))
        impacted = dag.active_dependents_of(store, doc["id"])
        if impacted:
            a._impacted_dependents = impacted
            ids_str = ", ".join(item["id"] for item in impacted)
            msg = (
                f"任务 {doc['id']} 已取消，但存在 {len(impacted)} 个活跃下游依赖任务受影响（{ids_str}），"
                "已自动进入 stalled（upstream_cancelled）并触发升级，请尽快人工重连或解除依赖。"
            )
            if msg not in store.warnings:
                store.warnings.append(msg)
        return
    wf = registry.workflow_for(store.work)
    spec = wf.task_type(doc["type"])
    if a.action == "complete":
        if getattr(a, "pr", None) is not None:
            doc["pr"] = a.pr
        if getattr(a, "conclusion", None) is not None:
            doc["conclusion"] = text(a.conclusion, 2048)
        registry.run_complete_hooks(store, doc, a, spec)
        outcome = evidence.check(store, doc)
        require(outcome["ready"], "验收条件未满足。", "INCOMPLETE", **outcome)
        doc["status"] = "done"
        return
    if a.action == "link":
        add_deps = dag.parse_depends_on(getattr(a, "depends_on", None))
        rm_deps = dag.parse_depends_on(getattr(a, "remove_depends_on", None))
        require(a.link or a.suite or add_deps or rm_deps,
                "需要 --link、--suite、--depends-on 或 --remove-depends-on。")
        if a.link or a.suite:
            bind_task(store, doc, a.link, a.suite)
        if add_deps or rm_deps:
            _update_task_depends_on(store, doc, wf, add_deps, rm_deps)
        return
    adv_ctx = dict(store=store, doc=doc, args=a, spec=spec, work=store.work)
    extend_repos(store, doc, a.add_repo)
    if a.case or a.suite:
        bind_task(store, doc, a.case, a.suite, replace=True)
    art_snap = getattr(a, "_artifact_snapshot", None)
    if art_snap is not None:
        registry.run_advance_hooks("before_artifact", adv_ctx)
        require(not a.candidate, "--artifact 与 --candidate 不能在同一条 advance 命令中同时指定。")
    if a.pr is not None:
        doc["pr"] = a.pr
    if getattr(a, "title", None) is not None:
        doc["title"] = text(a.title)
    if getattr(a, "body", None) is not None:
        doc["body"] = "" if a.body == "" else text(a.body, 120000)
    if a.decision:
        doc["decisions"].append(text(a.decision, 2048))
    for key in ("blocker", "conclusion", "branch"):
        value = getattr(a, key)
        if value is not None:
            doc[key] = "" if key == "blocker" and value == "" else text(value, 2048)
    if a.branch and doc.get("branches"):
        require(len(doc["repos"]) == 1 and a.branch == doc["branches"][doc["repos"][0]],
                "分支与已绑定工作树不符。", "CONFLICT")
    artifact_pinned = False
    if a.stage:
        stage_spec = spec.validate_transition(doc["status"], a.stage)
        if stage_spec.name != doc["status"]:
            dag.require_dependencies_done(store, doc, operation="task", action="advance")
        stage_ctx = dict(store=store, doc=doc, args=a, spec=spec, stage=stage_spec, work=store.work)
        registry.run_guards(stage_spec.enter_guards, stage_ctx, scope="enter")
        registry.run_advance_hooks("before_stage", adv_ctx)
        doc["status"] = stage_spec.name
        registry.run_prepares(stage_spec.enter_prepare, stage_ctx)
        artifact_pinned = bool(stage_ctx.get("artifact_pinned"))
    if a.env and a.env != doc["env"]:
        registry.run_advance_hooks("on_env_change", adv_ctx)
        doc["env"] = a.env
    registry.run_advance_hooks("after_stage", adv_ctx)
    if a.candidate and a.candidate != doc.get("candidate"):
        registry.run_advance_hooks("on_candidate_reset", adv_ctx)
        doc.pop("artifacts", None)
        doc.pop("artifact_digest", None)
        doc.pop("artifact_files", None)
        doc["candidate"] = evidence.label(a.candidate, field="candidate")
        doc["candidate_reset"] = doc.get("candidate_reset", 0) + 1
        doc["acceptance_rev"] += 1
    if a.acceptance is not None and text(a.acceptance, 2048) != doc["acceptance"]:
        doc.pop("default_acceptance", None)
        doc["acceptance"] = a.acceptance.strip()
        doc["acceptance_rev"] += 1
    if art_snap is not None and not artifact_pinned:
        registry.get_prepare("pin_artifact_digest")(adv_ctx)
    registry.run_advance_hooks("after_fields", adv_ctx)


def create(store, a, data, repos):
    kind = a.group
    if kind == "verify":
        return evidence.record(store, a, data)
    links = [] if kind == "task" else references(store, a.link)
    doc = dict(title=text(a.title), links=links, repos=repos, status="draft",
               body=text(data["body"], 120000) if "body" in data else "")
    if kind == "task":
        wf = registry.workflow_for(store.work)
        task_type = a.type or wf.default_task_type
        spec = wf.task_type(task_type)
        doc.update(status=spec.initial_stage, type=spec.name, env=a.env,
                   acceptance_rev=1, decisions=[], cases=[],
                   candidate=evidence.label(a.candidate, field="candidate") if a.candidate else None,
                   branch=text(a.branch) if a.branch else None, pr=a.pr)
        ctx = dict(store=store, doc=doc, args=a, data=data, repos=repos, spec=spec, work=store.work)
        registry.run_guards(spec.create_guards, ctx, scope="create")
        bind_task(store, doc, a.link, a.suite)
        deps = dag.validate_depends_on(store, None, getattr(a, "depends_on", None))
        if deps:
            doc["depends_on"] = deps
        registry.run_prepares(spec.create_prepare, ctx)
        doc.setdefault("level", "light")
        doc.setdefault("risk_factors", [])
    if kind == "issue":
        if store.work.get("repos"):
            require(repos, "问题必须指定仓库。")
        fp = digest([sorted(repos), text(a.fingerprint or a.title).casefold()])
        doc.update(status="open", priority=a.priority, fingerprint=fp, observations=[],
                   first_seen=now(), last_seen=now())
    if kind == "feedback":
        doc["status"] = "open"
    if kind in ("plan", "case"):
        doc.update(versions=[], version=0)
    if kind == "plan":
        _warn_if_plan_bloated(store, doc)
    if kind == "case":
        doc.update(tags=lines(a.tag), rules=evidence.rules(data.get("rules")))
    return doc


def _issue_created_at(doc):
    raw = doc.get("created", "")
    return evidence.moment(raw + "T00:00:00+00:00" if len(raw) == 10 else raw)


def _check_external_resolution(store, doc, external_fix, verify_ids):
    fix = text(external_fix, 512)
    vids = lines(verify_ids)
    require(vids, "外部或历史修复结案必须同时提供 --external-fix 与至少一条 --verify VER-*。")
    created_at = _issue_created_at(doc)
    reused_from = set()
    if doc.get("recurrence_of"):
        try:
            prev_issue = store.get(doc["recurrence_of"], "issue")
            reused_from.update(prev_issue.get("links", []))
            reused_from.update((prev_issue.get("resolution") or {}).get("verifications", []))
        except Error:
            pass
    for vid in vids:
        run = store.get(vid, "verify")
        require(vid not in reused_from and evidence.moment(run["executed"]) >= created_at,
                f"验证摘要 {vid} 早于当前问题创建时间或已用于前次结案，请提供新的观测或验证摘要。", "INCOMPLETE")
        require(not store.find("verify", field="supersedes", value=vid),
                f"验证摘要 {vid} 已被更正，请改用最新记录。", "INCOMPLETE")
        require(run["source"] != "gate",
                f"验证摘要 {vid} 仅为本地门禁摘要，外部修复结案需要 prod 观测或验证摘要。", "INCOMPLETE")
        require(run["env"] == "prod",
                f"外部修复结案需要 prod 环境的验证摘要（{vid} 环境为 {run['env']}）。", "INCOMPLETE")
        require(run["status"] not in ("fail", "error"),
                f"验证摘要 {vid} 未通过或受阻（{run['status']}），不能用于结案。", "INCOMPLETE")
        if run.get("repos"):
            require(set(run["repos"]).issubset(doc["repos"]),
                    f"验证摘要 {vid} 的仓库范围与当前问题不符。", "INCOMPLETE")
        if run.get("task"):
            linked_task = store.get(run["task"], "task")
            require(doc["id"] in linked_task["links"],
                    f"验证摘要 {vid} 属于未关联当前问题的任务 {run['task']}。", "INCOMPLETE")
        if run["results"]:
            require(run["status"] == "pass",
                    f"验证摘要 {vid} 含未通过或样本不足的用例（{run['status']}）。", "INCOMPLETE")
            for ref, item in run["results"].items():
                case_doc = store.get(ref.partition("@")[0], "case")
                require(set(case_doc["repos"]).issubset(doc["repos"]),
                        f"验证摘要 {vid} 中的用例 {ref} 超出当前问题的仓库范围。", "INCOMPLETE")
                try:
                    rule = evidence.pinned(store, ref)["rules"]
                    require(item == evidence.measure(rule, item["sample"]), "历史判据不再匹配。")
                except (Error, KeyError, TypeError):
                    raise Error("INCOMPLETE", f"验证摘要 {vid} 中的用例 {ref} 规则已失效或无法复核。") from None
        else:
            win = run.get("window")
            require(isinstance(win, dict) and win.get("coverage") is True,
                    f"无用例观测摘要 {vid} 缺少完整覆盖窗口（window.coverage=true），不能用于结案。", "INCOMPLETE")
    return dict(source="external", external_fix=fix, verifications=vids)


def _is_resolving_task(store, task):
    wf = registry.workflow_for(store.work)
    tspec = wf.task_types.get(task.get("type"))
    if tspec is None:
        return False
    return registry.is_resolving_task(wf, tspec)


def check_dependents(store, doc, *, resolving=False, external_fix=None, verify_ids=()):
    tasks_by_id = {t["id"]: t for t in store.find("task", linked=doc["id"])}
    for ref in doc.get("links", []):
        if "@" not in ref and ref not in tasks_by_id:
            try:
                obj = store.get(ref)
            except Error:
                continue
            if obj["kind"] == "task":
                tasks_by_id[obj["id"]] = obj
    tasks = list(tasks_by_id.values())
    pending_docs = [t for t in tasks if t["status"] not in CLOSED]
    pending = [t["id"] for t in pending_docs]
    if pending:
        work_name = store.work["name"]
        pending_tasks = [dict(id=t["id"], status=t["status"], rev=t.get("rev"), title=t.get("title", "")) for t in pending_docs]
        next_acts = [dict(action="check_task", cmd=f"./wf --work {work_name} task check {t['id']}",
                          reason=f"先完成或取消阻塞任务 {t['id']}（status={t['status']}）") for t in pending_docs[:5]]
        raise Error(
            "INCOMPLETE",
            f"关联任务仍未完成（{', '.join(pending)}），请先完成或取消上述任务后再归档/结案。",
            pending=pending,
            pending_tasks=pending_tasks,
            next_actions=next_acts,
        )
    if resolving:
        verified = [t for t in tasks if _is_resolving_task(store, t) and t["status"] == "done"
                    and evidence.check(store, t)["ready"]]
        if external_fix is not None or verify_ids:
            require(external_fix and verify_ids, "外部或历史修复结案必须同时提供 --external-fix 与 --verify VER-*。")
            if not verified:
                require(not any(_is_resolving_task(store, t) and t["status"] != "cancelled" for t in tasks),
                        "该问题已关联本地交付任务，请先补齐该任务的有效证据后再结案。", "INCOMPLETE")
                return _check_external_resolution(store, doc, external_fix, verify_ids)
        require(verified,
                "解决问题需要已完成且证据仍有效的交付任务；若为历史迁移、外部 PR 或运维配置修复，"
                "请先核实线上修复版本与 prod 观测摘要，经确认后同时提供 --external-fix 与 --verify VER-*；"
                "取消或暂缓请使用对应处置。",
                "INCOMPLETE", external_fix_supported=True)
    return None


def edit(store, doc, a, data):
    kind, action = a.group, a.action
    if kind == "task":
        edit_task(store, doc, a)
    elif kind == "issue":
        if action == "update":
            require(doc["status"] not in CLOSED, "已关闭问题不可调整优先级。", "INVALID_STATE")
            reason = text(a.reason, 2048)
            if doc["priority"] != a.priority:
                doc.setdefault("priority_history", []).append(
                    dict(at=now(), previous=doc["priority"], priority=a.priority, reason=reason))
                doc["priority"] = a.priority
        elif action == "observe":
            doc["observations"].append(dict(at=now(), note=text(a.note, 2048)))
            doc["last_seen"] = now()
        else:
            require(doc["status"] not in CLOSED, "已关闭的问题不能自动重开。", "INVALID_STATE")
            ext_fix = getattr(a, "external_fix", None)
            ext_verifies = getattr(a, "verify", []) or []
            if a.status != "resolved":
                require(ext_fix is None and not ext_verifies, "--external-fix 与 --verify 仅用于 resolved 结案。")
            resolution = None
            if a.status == "resolved":
                resolution = check_dependents(store, doc, resolving=True,
                                              external_fix=ext_fix, verify_ids=ext_verifies)
            if a.status == "in-progress":
                require(any(t["status"] not in CLOSED for t in store.find("task", linked=doc["id"])),
                        "正式处理需要活跃任务。", "TASK_REQUIRED")
            doc.update(status=a.status, reason=text(a.reason, 2048))
            if resolution:
                doc["resolution"] = resolution
                doc["links"] = list(dict.fromkeys(doc["links"] + resolution["verifications"]))
    elif kind in ("idea", "feedback"):
        require(doc["status"] not in CLOSED, "记录已结束。", "INVALID_STATE")
        if action == "promote":
            plan = store.get(a.plan, "plan")
            if doc["id"] not in plan["links"]:
                work_name = store.work["name"]
                raise Error(
                    "INVALID_INPUT",
                    f"方案 {plan['id']} 应先通过 --link 关联想法 {doc['id']}；若该想法已中途并入既有方案，可直接改用 idea archive 归档。",
                    expected=dict(plan_links_contains=doc["id"]),
                    actual=dict(plan_id=plan["id"], plan_links=plan.get("links", [])),
                    next_actions=[dict(
                        action="idea_archive",
                        cmd=f"./wf --work {work_name} idea archive {doc['id']} --rev {doc['rev']} --reason '已并入 {plan['id']}'",
                        reason="想法已并入既有方案时直接归档，无需回改方案 links",
                    )],
                )
            doc.update(status="done", reason="已转入 " + plan["id"])
        else:
            doc.update(status="archived", reason=text(a.reason))
    elif kind in ("case", "plan"):
        require(doc["status"] not in CLOSED, "停用或归档的记录只读。", "READ_ONLY")
        if action == "revise":
            if "title" in data:
                doc["title"] = text(data["title"])
            require(data, "请通过 --input - 传入更新。")
            if "body" in data:
                body = text(data["body"], 120000)
                doc["body"] = section(doc["body"], a.section, body) if a.section else body
            if "rules" in data:
                doc["rules"] = evidence.rules(data["rules"])
            doc["status"] = "draft"
            if kind == "plan":
                _warn_if_plan_bloated(store, doc)
        elif action in ("publish", "confirm"):
            require(doc["status"] == "draft", "只有草稿可以发布。", "INVALID_STATE")
            require(doc["body"], "需要说明文字。")
            doc["version"] += 1
            snapshot = {key: doc[key] for key in ("title", "body", "tags", "rules", "version") if key in doc}
            doc["versions"].append(dict(snapshot, published=now()))
            doc["status"] = "published" if kind == "case" else "confirmed"
        else:
            if kind == "plan":
                check_dependents(store, doc)
            doc.update(status="retired" if kind == "case" else "archived", reason=text(a.reason))
    else:
        raise Error("INVALID_INPUT", "不支持此写操作。")


def suite(store, a):
    name = text(a.name)
    require(re.fullmatch("[a-z][a-z0-9-]{0,63}", name), "套件请用小写英文短名。")
    cases = references(store, a.case)
    require(all("@" in c and store.get(c.split("@")[0])["status"] != "retired" for c in cases),
            "套件仅接受已发布且未停用的用例版本。")
    try:
        prev = store.get(name, "suite")
    except Error as exc:
        if exc.code != "NOT_FOUND":
            raise
        prev = None
    if prev:
        expected(prev["rev"], a.rev)
    else:
        require(a.rev in (None, 0), "新套件的期望版本应为零。", "CONFLICT")
    versions = prev["versions"] if prev else []
    version = len(versions) + 1
    doc = dict(title=name, body="", version=version, status="published",
               repos=sorted({repo for c in cases for repo in store.get(c.split("@")[0])["repos"]}),
               versions=versions + [dict(version=version, cases=cases, published=now())],
               links=sorted(set(cases + (prev["links"] if prev else []))))
    return doc, prev


def change(store, workspace, a, data):
    require(store.work["status"] == "active", "已归档的 Work 只读。", "READ_ONLY")
    kind, action = a.group, a.action
    entity_kind = "retro" if kind == "feedback" else kind
    if ((action in ("create", "record", "run") and kind in ("idea", "issue", "plan", "case", "task", "verify", "feedback"))
            or (kind == "case" and action == "suite")):
        wf_entities = registry.workflow_for(store.work).entities
        require(entity_kind in wf_entities, f"当前 Work 的工作流未启用 {entity_kind} 记录类型。", "INVALID_STATE")
    payload_examples = {
        "verify": {"samples": {"CASE-xxxxxxxxxxxx@1": {"status": "pass"}}},
        "case": {"body": "质检说明", "rules": {"runner": "checklist-v1"}},
    }
    fields(data, ("title", "body", "rules") if kind == "case" and action == "revise" else
           ("body", "rules") if kind == "case" else
           ("samples", "summary", "window") if kind == "verify" else ("body",),
           example=payload_examples.get(kind, {"body": "正文说明"}))
    if kind == "case" and action == "suite":
        kind = "suite"
    if kind == "task" and action == "create" and getattr(a, "type", None) is None:
        a.type = registry.workflow_for(store.work).default_task_type
    fingerprint = digest([{k: v for k, v in vars(a).items()
                           if k not in ("dry_run", "work", "json", "key", "input")}, data])
    raw_key = getattr(a, "key", None)
    key = digest(text(raw_key, 128)) if raw_key else None
    if key:
        duplicate = store.replay(key, fingerprint)
        if duplicate:
            return dict(brief(duplicate), replayed=True)
    prev = None
    if kind == "suite":
        doc, prev = suite(store, a)
    elif action in ("create", "record", "run"):
        repos = list(dict.fromkeys(workspace.resource(r, store.work)["alias"] for r in getattr(a, "repo", [])))
        doc = create(store, a, data, repos)
        if kind == "issue":
            matches = store.find(kind, field="fingerprint", value=doc["fingerprint"])
            active = next((m for m in matches if m["status"] not in CLOSED), None)
            if active:
                return dict(brief(active), duplicate=True)
            if matches:
                # 旧记录可能后来追加过观测，复发链按创建顺序连接。
                previous = max(matches, key=lambda item: item["created"])
                if previous["status"] == "cancelled" and a.reason is None:
                    return dict(brief(previous), duplicate=True, requires_reason=True)
                doc["recurrence_of"] = previous["id"]
                doc["links"].append(previous["id"])
                if a.reason is not None:
                    doc["recurrence_reason"] = text(a.reason, 2048)
            else:
                require(a.reason is None, "只有复发的问题需要重新登记理由。")
    elif kind == "task" and action == "signoff":
        prev = store.get(a.id, "task")
        expected(prev["rev"], a.rev)
        require(prev["status"] not in CLOSED, "已结束任务不可签收。", "READ_ONLY")
        outcome = evidence.check(store, prev)
        expected_dig = outcome.get("review_digest")
        require(expected_dig, "当前任务不需要人工签收，或尚缺前置门禁/验收证据，请先运行 task check 补齐缺口。",
                "INVALID_STATE", gaps=outcome.get("gaps", []))
        provided = text(a.digest, 128)
        require(provided == expected_dig,
                "签收摘要已过期或不匹配（产物、范围或证据已变更），请重新运行 task check 核对最新 review_digest 并重新取得用户批准。",
                "CONFLICT", expected_digest=expected_dig)
        path = safe(store.home / "config" / "reviews" / (prev["id"] + ".json"))
        content = json.dumps({"digest": expected_dig}, ensure_ascii=False) + "\n"
        before = read(path) if path.is_file() else None
        if not a.dry_run and before != content:
            publish(path, content, before)
        return dict(id=prev["id"], rev=prev["rev"], digest=expected_dig,
                    path=str(path.relative_to(ROOT)), signed=True)
    else:
        prev = store.get(a.id, kind)
        expected(prev["rev"], a.rev)
        doc = deepcopy(registry.apply_view(prev, store.work))
        if kind == "task" and action == "advance":
            a.add_repo = [workspace.resource(r, store.work)["alias"] for r in a.add_repo]
        edit(store, doc, a, data)
        if doc == prev:
            return dict(brief(prev), unchanged=True)
    if prev:
        doc.update(id=prev["id"], created=prev["created"], rev=prev["rev"] + 1,
                   _requests=dict(prev.get("_requests", {})))
    else:
        uid = a.name if kind == "suite" else PREFIX[kind] + "-" + uuid4().hex[:12]
        doc.update(id=uid, created=now(), rev=1, _requests={})
    doc.update(kind=kind, schema=1, updated=now())
    if key:
        doc["_requests"][key] = fingerprint
    if not a.dry_run:
        store.write(doc, prev)
    out = without_private(doc)
    if isinstance(out.get("versions"), list):
        out["versions"] = [
            {k: entry[k] for k in ("version", "published", "title", "cases") if k in entry}
            if isinstance(entry, dict) else entry
            for entry in out["versions"]
        ]
    if kind == "task" and action == "cancel":
        impacted = getattr(a, "_impacted_dependents", None)
        if impacted:
            out["impacted_dependents"] = impacted
    if prev and kind == "task" and action == "advance":
        inv, effects = _compute_advance_effects(prev, doc)
        if inv:
            out["invalidated"] = inv
        if effects:
            out["side_effects"] = effects
        if a.dry_run and (inv or effects):
            for eff in effects:
                if eff["message"] not in store.warnings:
                    store.warnings.append(eff["message"])
            if inv:
                msg = f"本次推进将使历史凭据/范围失效：{', '.join(inv)}。"
                if msg not in store.warnings:
                    store.warnings.append(msg)
        else:
            for eff in effects:
                if eff.get("irreversible") and eff["message"] not in store.warnings:
                    store.warnings.append(eff["message"])
    return out


def _compute_advance_effects(prev, doc):
    invalidated = []
    if doc.get("acceptance_rev") != prev.get("acceptance_rev"):
        invalidated.append("acceptance_rev")
    if doc.get("candidate_reset", 0) != prev.get("candidate_reset", 0):
        invalidated.append("candidate_reset")
    if prev.get("code_review") is not None and doc.get("code_review") is None:
        invalidated.append("code_review")
    if prev.get("deployment") is not None and doc.get("deployment") is None:
        invalidated.append("deployment")
    if prev.get("gates") and not doc.get("gates"):
        invalidated.append("gates")

    effects = []
    prev_risks = set(prev.get("risk_factors") or ())
    new_risks = set(doc.get("risk_factors") or ())
    if "production_observation" in (new_risks - prev_risks):
        effects.append(dict(
            kind="risk_locked",
            field="risk_factors",
            value="production_observation",
            irreversible=True,
            message="已锁定 production_observation 风险（自动升级为 standard，须固定部署事实并满足 hours>=1 整小时生产观测窗，切回 --env sat 不会自动移除）。常规发布可直接走 sat 结单 + task deliver 补录 prod 事实。",
        ))
    if doc.get("level") != prev.get("level"):
        effects.append(dict(
            kind="level_changed",
            field="level",
            previous=prev.get("level"),
            value=doc.get("level"),
            irreversible=False,
            message=f"任务风险等级从 {prev.get('level')} 变更为 {doc.get('level')}。",
        ))
    if doc.get("env") == "prod" and prev.get("env") != "prod" and "production_observation" not in new_risks:
        effects.append(dict(
            kind="env_prod_no_obs_lock",
            field="env",
            value="prod",
            irreversible=False,
            message="已记录 env=prod（未锁定 1h 生产观测窗）；如需多小时稳定期观测请显式切到 --stage observing 或传 --risk production_observation。",
        ))
    return invalidated, effects


def resolve_task(store, a):
    if getattr(a, "id", None) or a.task:
        return store.get(getattr(a, "id", None) or a.task, "task")
    issue = getattr(a, "issue", None)
    if issue:
        obj = store.get(issue, "issue")
        issue = obj["id"]
    def matches(task):
        aliases = [a.repo] if a.repo else (task.get("repos") or [])
        branches = task.get("branches") or {}
        if a.branch and not any(branches.get(r, task.get("branch")) == a.branch for r in aliases):
            return False
        if a.commit:
            commits_map = task.get("commits") or {}
            commits = [commits_map.get(r, "") or "" for r in aliases]
            if not any(c.startswith(a.commit) for c in [task.get("candidate") or "", *commits]):
                return False
        return pr_matches(task.get("pr"), a.pr)

    qtext = text(a.query) if a.query is not None else None
    tasks = [t for t in store.find("task", linked=issue, query=qtext, repo=a.repo)
             if t["status"] not in CLOSED and matches(t)]
    require(len(tasks) == 1, "无法唯一确定任务。", "AMBIGUOUS" if tasks else "NOT_FOUND",
            candidates=[brief(t) for t in tasks[:20]])
    return tasks[0]


BODY_PREVIEW_LIMIT = 500


FEEDBACK_EXCERPT_LIMIT = 120


def _feedback_excerpt(body, limit=FEEDBACK_EXCERPT_LIMIT):
    compact = " ".join((body or "").split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 3] + "..."


def open_feedback_for(store, target_ids, *, limit=10):
    """查询关联到指定记录 ID 列表的未归档批注/反馈紧凑摘要（按更新时间倒序去重，最多 10 条）。"""
    seen, items = set(), []
    for tid in target_ids:
        if not tid:
            continue
        for fb in store.find("feedback", status="open", linked=tid, limit=limit):
            uid = fb["id"]
            if uid in seen:
                continue
            seen.add(uid)
            items.append(dict(
                id=uid,
                title=fb.get("title", ""),
                excerpt=_feedback_excerpt(fb.get("body", "")),
                updated=fb.get("updated", ""),
            ))
    items.sort(key=lambda x: x["id"])
    items.sort(key=lambda x: x["updated"], reverse=True)
    return items[:limit]


def context(store, task):
    outcome = evidence.check(store, task)
    work_name = store.work["name"]
    related = []
    plan_ids = []
    for ref in task["links"]:
        try:
            uid = ref.split("@")[0]
            obj = store.get(uid)
            if "@" in ref and obj["kind"] in ("case", "suite"):
                snap = evidence.pinned(store, ref, obj["kind"])
                entry = dict(
                    id=obj["id"],
                    kind=obj["kind"],
                    ref=ref,
                    title=snap.get("title", obj["title"]),
                    version=snap["version"],
                    status="published",
                    current_status=obj["status"],
                    current_rev=obj["rev"],
                    current_version=obj.get("version"),
                    repos=obj.get("repos", []),
                    published=snap.get("published"),
                    read_hint=f"./wf --work {work_name} {obj['kind']} show {obj['id']} --version {snap['version']}",
                )
                if obj["kind"] == "case":
                    entry["rules"] = snap["rules"]
                else:
                    entry["cases"] = snap["cases"]
            else:
                ver_suffix = (
                    f" --version {obj['version']}"
                    if (obj["kind"] == "plan" and obj.get("status") in ("confirmed", "archived")
                        and type(obj.get("version")) is int and obj["version"] > 0)
                    else ""
                )
                entry = dict(
                    brief(obj),
                    ref=ref,
                    read_hint=f"./wf --work {work_name} {obj['kind']} show {obj['id']}{ver_suffix}",
                )
                if obj["kind"] == "plan":
                    plan_ids.append(obj["id"])
                    heads = markdown_headings(obj.get("body", ""))
                    if heads:
                        entry["headings"] = heads
                elif obj.get("conclusion"):
                    entry["conclusion"] = obj["conclusion"][:160]
            related.append(entry)
        except Error as exc:
            related.append(dict(ref=ref, error=exc.code))
    siblings = []
    seen_sibs = {task["id"]}
    for pid in plan_ids:
        for sib in store.find("task", linked=pid):
            if sib["id"] in seen_sibs or sib["status"] == "cancelled":
                continue
            seen_sibs.add(sib["id"])
            item = dict(
                id=sib["id"],
                title=sib["title"],
                status=sib["status"],
                plan=pid,
                read_hint=f"./wf --work {work_name} task show {sib['id']}",
            )
            if sib.get("conclusion"):
                item["conclusion"] = sib["conclusion"][:240]
            if sib.get("decisions"):
                item["decisions"] = [d[:160] for d in sib["decisions"][-2:]]
            if sib.get("depends_on"):
                item["depends_on"] = list(sib["depends_on"])
            siblings.append((sib["status"] == "done" and bool(sib.get("conclusion")), sib.get("updated") or "", item))
    siblings.sort(key=lambda x: x[1], reverse=True)
    siblings.sort(key=lambda x: x[0], reverse=True)
    results = evidence.effective_runs(store.find("verify", linked=task["id"]))[:5]
    summary = {k: v for k, v in without_private(task).items()
               if k not in ("body", "schema", "next", "acceptance_digest", "acceptance_ref")}
    out = dict(task=summary, related=related, verifications=[brief(v) for v in results], check=outcome)
    if siblings:
        out["siblings"] = [x[2] for x in siblings[:5]]
    open_fb = open_feedback_for(store, [task["id"], *plan_ids])
    if open_fb:
        out["open_feedback"] = open_fb
    raw_body = (task.get("body") or "").strip()
    if raw_body:
        if len(raw_body) <= BODY_PREVIEW_LIMIT:
            out["body"] = raw_body
            out["body_truncated"] = False
        else:
            out["body_preview"] = raw_body[:BODY_PREVIEW_LIMIT]
            out["body_truncated"] = True
            out["body_length"] = len(raw_body)
            out["body_read_hint"] = f"./wf --work {work_name} task show {task['id']}"
    return out


def task_summary(store, task, fmt="markdown"):
    """产出 5 行脱敏单源交付摘要，供外部协作台账（如 Orca Item / PR 描述）直接复用。"""
    tid = task["id"]
    repos = task.get("repos") or []
    gates_map = task.get("gates") or {}
    gate_parts = []
    for alias, vid in sorted(gates_map.items()):
        detail = ""
        try:
            run = store.get(vid, "verify")
            passed = run.get("passed")
            if isinstance(passed, dict) and passed:
                detail = " (" + ", ".join(f"{k}={v}" for k, v in passed.items()) + ")"
        except Error:
            pass
        gate_parts.append(f"`{alias}`: `{vid}`{detail}")
    gates_text = "；".join(gate_parts) if gate_parts else "无"

    outcome = evidence.check(store, task)
    cr = outcome.get("code_review")
    if isinstance(cr, dict) and (cr.get("required", 0) > 0 or cr.get("passed", 0) > 0 or cr.get("blocked", 0) > 0):
        cr_text = f"盲审 `{cr.get('passed', 0)}/{cr.get('required', 0)}`" + ("（已通过）" if cr.get("ready") else "（未就绪）")
    else:
        cr_text = "免盲审"
    non_gate_vers = [
        v for v in evidence.effective_runs(store.find("verify", linked=tid))
        if v.get("source") != "gate"
    ][:5]
    if non_gate_vers:
        ver_text = ", ".join(f"`{v['id']}`({v.get('env', '?')}/{v.get('status', '?')})" for v in non_gate_vers)
    else:
        ver_text = "无"

    conclusion = " ".join((task.get("conclusion") or "").split())
    if len(conclusion) > 240:
        conclusion = conclusion[:237] + "..."
    repos_text = ", ".join(f"`{r}`" for r in repos) if repos else "无"
    pr_text = format_pr(task.get("pr"))

    lines_out = [
        f"- **任务**：`{tid}` {task.get('title', '')}（`{task.get('status')}` / `{task.get('level')}` / `env={task.get('env')}`）",
        f"- **PR / 仓库**：{pr_text}（{repos_text}）",
        f"- **门禁**：{gates_text}",
        f"- **审查 / 验收**：{cr_text}；验收 {ver_text}",
        f"- **结论**：{conclusion or '待补充'}",
    ]
    if fmt == "json":
        return dict(
            id=tid,
            format=fmt,
            ready=outcome["ready"],
            fields=dict(
                id=tid,
                title=task.get("title", ""),
                status=task.get("status"),
                level=task.get("level"),
                env=task.get("env"),
                repos=repos,
                pr=task.get("pr"),
                gates=gates_map,
                code_review=cr,
                verifications=[dict(id=v["id"], env=v.get("env"), status=v.get("status")) for v in non_gate_vers],
                conclusion=conclusion or None,
            ),
        )
    return dict(
        id=tid,
        format=fmt,
        ready=outcome["ready"],
        lines=lines_out,
        markdown="\n".join(lines_out),
    )
