"""业务写入只发布一个对象。关联从发起方记录，反向引用通过索引查询。"""
import re
from copy import deepcopy
from uuid import uuid4

from . import evidence, levels
from .core import (CLOSED, Error, brief, digest, expected, fields, lines, now, require,
                   text, without_private)


STAGES = {
    "accepted": ("investigating", "designing", "implementing", "verifying"),
    "investigating": ("designing", "implementing", "verifying"),
    "designing": ("implementing", "verifying"),
    "implementing": ("verifying",),
    "verifying": ("implementing", "observing"),
    "observing": ("implementing", "verifying"),
}
PREFIX = {"task": "TASK", "issue": "ISS", "plan": "PLAN", "case": "CASE",
          "verify": "VER", "idea": "IDEA", "feedback": "FB"}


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


def section(body, name, replacement=None):
    name = text(name)
    match = re.search(r"^##[ \t]+" + re.escape(name) + r"[ \t]*\n(.*?)(?=^#{1,2} |\Z)", body, re.I | re.M | re.S)
    require(match, "章节不存在。", "NOT_FOUND")
    if replacement is None:
        return match[1].strip()
    return body[:match.start(1)] + replacement.strip() + "\n\n" + body[match.end(1):]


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
        if obj["kind"] in ("case", "plan"):
            require(set(obj["repos"]).issubset(doc["repos"]), "用例或方案超出任务的仓库范围。")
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
    if doc["type"] == "delivery":
        active = {r["alias"] for r in store.repos if r["mode"] == "active"}
        require(set(added) <= active, "参考仓不能加入交付范围。", "READ_ONLY")
        # 保留已测试的各仓提交，组合候选必须等新仓门禁重新生成。
        doc["candidate"] = None
        doc.pop("code_review", None)
        if doc.pop("deployment", None):
            doc["acceptance_rev"] += 1
    if doc.get("branch"):
        for alias in doc["repos"]:
            doc.setdefault("branches", {}).setdefault(alias, doc["branch"])
        doc["branch"] = None
    doc["repos"].extend(added)
    doc["scope_rev"] = doc.get("scope_rev", 0) + 1


def edit_task(store, doc, a):
    require(doc["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
    if a.action == "complete":
        levels.review(doc, a.review)
        outcome = evidence.check(store, doc)
        require(outcome["ready"], "验收条件未满足。", "INCOMPLETE", **outcome)
        doc["status"] = "done"
        return
    if a.action == "cancel":
        doc.update(status="cancelled", reason=text(a.reason))
        return
    if a.action == "link":
        require(a.link or a.suite, "需要 --link 或 --suite。")
        bind_task(store, doc, a.link, a.suite)
        return
    extend_repos(store, doc, a.add_repo)
    if a.case or a.suite:
        bind_task(store, doc, a.case, a.suite, replace=True)
    if a.stage:
        require(a.stage == doc["status"] or a.stage in STAGES[doc["status"]],
                "不允许这一阶段转换。", "INVALID_STATE")
        if a.stage != "observing" and doc.get("deployment"):
            from . import delivery
            dep = doc.pop("deployment")
            restored = delivery.candidate_for(doc["repos"], doc.get("commits")) or dep.get("tested_candidate")
            doc["candidate"] = restored
            # 撤销部署也撤销时间窗，即使线上版本恰好等于受测提交。
            doc["acceptance_rev"] += 1
        doc["status"] = a.stage
    if a.env and a.env != doc["env"]:
        if doc.pop("deployment", None):
            from . import delivery
            doc["candidate"] = delivery.candidate_for(doc["repos"], doc.get("commits")) or doc.get("candidate")
        doc["env"] = a.env
        doc["acceptance_rev"] += 1
    levels.classify(doc, a.level, a.risk, a.reason)
    if a.pr is not None:
        doc["pr"] = a.pr
    if a.decision:
        doc["decisions"].append(text(a.decision, 2048))
    for key in ("next", "blocker", "conclusion", "branch"):
        value = getattr(a, key)
        if value is not None:
            doc[key] = "" if key == "blocker" and value == "" else text(value, 2048)
    if a.branch and doc.get("branches"):
        require(len(doc["repos"]) == 1 and a.branch == doc["branches"][doc["repos"][0]],
                "分支与已绑定工作树不符。", "CONFLICT")
    if a.candidate and a.candidate != doc.get("candidate"):
        doc.pop("code_review", None)
        doc.pop("gates", None)
        doc.pop("commits", None)
        doc.pop("baselines", None)
        doc.pop("policies", None)
        doc.pop("deployment", None)
        doc.pop("gate_rechecks", None)
        doc["candidate"] = evidence.label(a.candidate)
        doc["candidate_reset"] = doc.get("candidate_reset", 0) + 1
        doc["acceptance_rev"] += 1
    if a.acceptance is not None and text(a.acceptance, 2048) != doc["acceptance"]:
        doc.pop("default_acceptance", None)
        doc["acceptance"] = a.acceptance.strip()
        doc["acceptance_rev"] += 1
    snapshot = getattr(a, "_review_snapshot", None)
    if snapshot is not None:
        from . import delivery
        for alias, branch in snapshot["branches"].items():
            delivery.bind(doc, alias, branch)
        levels.classify(doc, risks=snapshot["risks"])
        levels.review(doc, a.review, snapshot=snapshot)
    else:
        levels.review(doc, a.review)
    if any(getattr(a, k, None) is not None for k in ("deployed_at", "deploy_version", "deploy_source", "deploy_note")):
        from . import delivery
        require(doc["type"] == "delivery" and doc["status"] == "observing" and doc["env"] == "prod",
                "固定部署事实须在交付任务的 prod/observing 阶段执行。", "INVALID_STATE")
        require(a.deployed_at and a.deploy_source, "固定部署事实必须同时提供 --deployed-at 与 --deploy-source。")
        deployed_at = evidence.moment(a.deployed_at).isoformat()
        source = text(a.deploy_source, 512)
        note = text(a.deploy_note, 1024) if a.deploy_note is not None else None
        require((doc.get("code_review") or {}).get("verdict") != "blocked",
                "存在阻塞代码审查，不能固定或沿用部署凭据。", "INCOMPLETE")
        require(not doc.get("gate_rechecks"), "门禁重测未通过，不能更新部署凭据。", "INCOMPLETE")
        prev_dep = doc.get("deployment")
        prev_valid = delivery.has_verified_deployment(store, doc)
        if prev_valid:
            tested_candidate = prev_dep["tested_candidate"]
            tested_commits = dict(prev_dep["tested_commits"])
            base_gates = dict(prev_dep["gates"])
            base_review = deepcopy(prev_dep["code_review"])
        else:
            check_doc = deepcopy(doc)
            check_doc.pop("deployment", None)
            deploy_gaps = []
            delivery.check(store, check_doc, deploy_gaps)
            require(not deploy_gaps, "进入生产观察固定交付依据前，必须完成各仓有效门禁与代码审查。",
                    "INCOMPLETE", gaps=deploy_gaps)
            tested_candidate = delivery.candidate_for(doc["repos"], doc.get("commits")) or doc.get("candidate")
            require(tested_candidate, "缺少已测试的候选版本。", "INCOMPLETE")
            tested_commits = dict(doc.get("commits", {}))
            base_gates = dict(doc.get("gates", {}))
            base_review = deepcopy(doc.get("code_review"))
        deploy_version = evidence.label(a.deploy_version) if a.deploy_version else tested_candidate
        if deploy_version != tested_candidate:
            require(note, "部署版本与受测版本不一致时，必须通过 --deploy-note 说明映射依据。")
        new_dep = dict(version=deploy_version, at=deployed_at, source=source, note=note,
                       tested_candidate=tested_candidate, tested_commits=tested_commits,
                       gates=base_gates, code_review=base_review, verified_at=now())
        changed = (not prev_dep or not prev_valid or prev_dep.get("version") != deploy_version
                   or evidence.moment(prev_dep["at"]) != evidence.moment(deployed_at)
                   or prev_dep.get("source") != source or prev_dep.get("note") != note)
        if changed:
            doc["deployment"] = new_dep
            doc["candidate"] = deploy_version
            doc["acceptance_rev"] += 1


def create(store, a, data, repos):
    kind = a.group
    if kind == "verify":
        return evidence.record(store, a, data)
    links = [] if kind == "task" else references(store, a.link)
    doc = dict(title=text(a.title), links=links, repos=repos, status="draft",
               body=text(data["body"], 120000) if "body" in data else "")
    if kind == "task":
        require(repos, "正式任务需要至少一个仓库。")
        if a.type == "delivery":
            require(set(repos) <= {r["alias"] for r in store.repos if r["mode"] == "active"},
                    "参考仓不能加入交付范围。", "READ_ONLY")
        doc.update(status="accepted", type=a.type, env=a.env,
                   acceptance_rev=1, decisions=[], cases=[],
                   next=text(a.next, 2048) if a.next else "",
                   candidate=evidence.label(a.candidate) if a.candidate else None,
                   branch=text(a.branch) if a.branch else None, pr=a.pr)
        bind_task(store, doc, a.link, a.suite)
        levels.classify(doc, a.level, a.risk)
        if a.acceptance is None:
            require(doc["type"] == "delivery", "回测、调查和审查任务需要明确验收条件。")
            doc["acceptance"] = "完成目标改动，代码审查无阻塞并通过对应版本测试门禁。"
            doc["default_acceptance"] = True
        else:
            doc["acceptance"] = text(a.acceptance, 2048)
        for existing in store.find("task", field="title", value=doc["title"]):
            require(existing["status"] in CLOSED or set(existing["repos"]) != set(repos),
                    "存在同名活跃任务。", "CONFLICT", existing=brief(existing))
    if kind == "issue":
        require(repos, "问题必须指定仓库。")
        fp = digest([sorted(repos), text(a.fingerprint or a.title).casefold()])
        doc.update(status="open", priority=a.priority, fingerprint=fp, observations=[],
                   first_seen=now(), last_seen=now())
    if kind in ("plan", "case"):
        doc.update(versions=[], version=0)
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
    pending = [t["id"] for t in tasks if t["status"] not in CLOSED]
    require(not pending, "关联任务仍未完成。", "INCOMPLETE", pending=pending)
    if resolving:
        verified = [t for t in tasks if t["type"] == "delivery" and t["status"] == "done"
                    and evidence.check(store, t)["ready"]]
        if external_fix is not None or verify_ids:
            require(external_fix and verify_ids, "外部或历史修复结案必须同时提供 --external-fix 与 --verify VER-*。")
            if not verified:
                require(not any(t["type"] == "delivery" and t["status"] != "cancelled" for t in tasks),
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
            require(doc["id"] in plan["links"], "方案应先通过 --link 关联想法。")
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
    fields(data, ("title", "body", "rules") if kind == "case" and action == "revise" else
           ("body", "rules") if kind == "case" else
           ("samples", "summary", "window") if kind == "verify" else ("body",))
    if kind == "case" and action == "suite":
        kind = "suite"
    fingerprint = digest([{k: v for k, v in vars(a).items()
                           if k not in ("dry_run", "work", "json", "key", "input")}, data])
    key = digest(text(a.key, 128)) if a.key else None
    if key:
        duplicate = store.replay(key, fingerprint)
        if duplicate:
            return dict(brief(duplicate), replayed=True)
    prev = None
    if kind == "suite":
        doc, prev = suite(store, a)
    elif action in ("create", "record", "run"):
        repos = list(dict.fromkeys(workspace.repo(r, store.work)["alias"] for r in getattr(a, "repo", [])))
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
    else:
        prev = store.get(a.id, kind)
        expected(prev["rev"], a.rev)
        doc = deepcopy(levels.view(prev))
        if kind == "task" and action == "advance":
            a.add_repo = [workspace.repo(r, store.work)["alias"] for r in a.add_repo]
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
    return without_private(doc)


def resolve_task(store, a):
    if getattr(a, "id", None) or a.task:
        return store.get(getattr(a, "id", None) or a.task, "task")
    issue = getattr(a, "issue", None)
    if issue:
        obj = store.get(issue, "issue")
        issue = obj["id"]
    def matches(task):
        aliases = [a.repo] if a.repo else task["repos"]
        branches = task.get("branches", {})
        if a.branch and not any(branches.get(r, task.get("branch")) == a.branch for r in aliases):
            return False
        if a.commit:
            commits = [task.get("commits", {}).get(r, "") for r in aliases]
            if not any(c.startswith(a.commit) for c in [task.get("candidate") or "", *commits]):
                return False
        return not a.pr or task.get("pr") == a.pr

    tasks = [t for t in store.find("task", linked=issue, query=a.query, repo=a.repo)
             if t["status"] not in CLOSED and matches(t)]
    require(len(tasks) == 1, "无法唯一确定任务。", "AMBIGUOUS" if tasks else "NOT_FOUND",
            candidates=[brief(t) for t in tasks[:20]])
    return tasks[0]


def context(store, task):
    outcome = evidence.check(store, task)
    related = []
    for ref in task["links"]:
        try:
            obj = store.get(ref.split("@")[0])
            entry = dict(brief(obj), ref=ref)
            if obj["kind"] == "case" and "@" in ref:
                entry["rules"] = evidence.pinned(store, ref, "case")["rules"]
            related.append(entry)
        except Error as exc:
            related.append(dict(ref=ref, error=exc.code))
    results = evidence.effective_runs(store.find("verify", linked=task["id"]))[:5]
    summary = {k: v for k, v in without_private(task).items() if k != "body"}
    return dict(task=summary, related=related, verifications=[brief(v) for v in results],
                check=outcome, next=task.get("next"), actions=[] if task["status"] in CLOSED else
                ["complete"] if outcome["ready"] else ["check", "advance"])
