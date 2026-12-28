"""统一只读上下文装配与独立盲审视图投影（严格隔离历史审查结论与开发备注）。"""
import shlex

from . import evidence, packs, records, registry
from .core import CLOSED, Error, brief, require, text

REVIEW_TASK_FIELDS = (
    "id", "kind", "type", "title", "level", "risk_factors",
    "repos", "env", "acceptance", "rev", "updated", "branch", "branches",
)


def slim_resource(ws, work, entry):
    slim = {k: entry[k] for k in ("alias", "name", "kind", "mode", "path", "defaultBranch", "testPhases") if k in entry}
    hints = ws.env_hints(work, entry)
    if hints:
        slim["env_hints"] = hints
    return slim


def _compact_skill_desc(raw, max_bytes=42):
    if not isinstance(raw, str):
        return ""
    s = " ".join(raw.split())
    if len(s.encode("utf-8")) <= max_bytes:
        return s
    for sep in ("：", "。", "；", "（", "，", ". ", ": ", " - ", ", "):
        head = s.split(sep, 1)[0].strip()
        if 2 <= len(head) and len(head.encode("utf-8")) <= max_bytes:
            return head
    # 无标点超长英文/混合描述按词边界安全截断，避免半词断裂
    if " " in s:
        acc = []
        used = 0
        for tok in s.split(" "):
            add = len(tok.encode("utf-8")) + (1 if acc else 0)
            if used + add > max_bytes:
                break
            acc.append(tok)
            used += add
        if acc:
            while len(acc) > 1 and acc[-1].lower().rstrip(".,;:-/") in ("and", "or", "for", "of", "in", "to", "with", "the", "a", "an"):
                acc.pop()
            return " ".join(acc).rstrip(".,;:-/、的与及或在为和并")
    out = []
    used = 0
    for ch in s:
        b = len(ch.encode("utf-8"))
        if used + b > max_bytes:
            break
        out.append(ch)
        used += b
    return "".join(out).rstrip(".,;:-/、的与及或在为和并")


def _compact_skills(skills):
    out = []
    for item in skills:
        entry = {
            "name": item["name"],
            "path": item["path"],
            "description": _compact_skill_desc(item.get("description", "")),
            "scope": item.get("scope"),
        }
        if item.get("vendor"):
            entry["vendor"] = item["vendor"]
        out.append(entry)
    return out


def base_context_payload(ws, work):
    wf = packs.resolve_workflow(work)
    if wf.autonomy.mode == "closed-loop":
        packs.validate_autonomy_repos(wf, ws.repos(work))
    out = dict(
        work=work["name"],
        pack=work.get("pack") or "coding",
        autonomy=wf.autonomy.to_payload(),
        skills=_compact_skills(packs.discover_work_skills(work)),
    )
    manifest = ws.manifest(work["name"])
    if manifest.get("worktreeBaseDir"):
        out["worktreeBaseDir"] = manifest["worktreeBaseDir"]
    pr = ws.personal_rules()
    if pr["exists"]:
        out["personal_rules"] = {k: pr[k] for k in ("path", "version", "body")}
    pkr = ws.pack_rules(work)
    if pkr["exists"]:
        out["pack_rules"] = {k: pkr[k] for k in ("path", "version", "body")}
    rules = ws.rules(work)
    if rules["exists"]:
        out["work_rules"] = {k: rules[k] for k in ("path", "version", "body")}
    return out


def task_context_payload(store, ws, task, args=None):
    ctx = records.context(store, task)
    base = base_context_payload(ws, store.work)
    ctx.update(base)
    ctx["repo_details"] = [slim_resource(ws, store.work, ws.resource(alias, store.work)) for alias in task["repos"]]
    all_res = ws.resources(store.work)
    if any(r.get("kind", "git") != "git" for r in all_res):
        ctx["resources"] = [slim_resource(ws, store.work, r) for r in all_res]
    for ext in registry.cli_extensions():
        enrich = ext.get("enrich_context")
        if enrich:
            enrich(store, ws, args, task, ctx)
    return ctx


def review_view_payload(store, ws, task, args):
    """独立盲审视角：只暴露目标、约束、验收条件、关联方案/用例与待审版本，严格隔离历史审查结论与开发备注。"""
    work_name = store.work["name"]
    related = []
    for ref in task.get("links", ()):
        try:
            uid = ref.split("@")[0]
            obj = store.get(uid)
            if "@" in ref and obj["kind"] in ("case", "suite"):
                snap = evidence.pinned(store, ref, obj["kind"])
                entry = dict(
                    id=obj["id"], kind=obj["kind"], ref=ref,
                    title=snap.get("title", obj["title"]), version=snap["version"],
                    status="published", current_status=obj["status"],
                    current_rev=obj["rev"], current_version=obj.get("version"),
                    repos=obj.get("repos", []), published=snap.get("published"),
                    read_hint=f"./wf --work {work_name} {obj['kind']} show {obj['id']} --version {snap['version']}",
                )
                if obj["kind"] == "case":
                    entry["rules"] = snap["rules"]
                else:
                    entry["cases"] = snap["cases"]
            else:
                rel_brief = {k: v for k, v in brief(obj).items() if k != "status"}
                entry = dict(rel_brief, ref=ref)
                if obj["kind"] == "plan":
                    ver_suffix = (
                        f" --version {obj['version']}"
                        if (obj.get("status") in ("confirmed", "archived")
                            and type(obj.get("version")) is int and obj["version"] > 0)
                        else ""
                    )
                    entry["read_hint"] = f"./wf --work {work_name} plan show {obj['id']}{ver_suffix} --view review"
                    heads = records.markdown_headings(obj.get("body", ""))
                    if heads:
                        entry["headings"] = heads
            related.append(entry)
        except Error as exc:
            related.append(dict(ref=ref, error=exc.code))
    base = base_context_payload(ws, store.work)
    out = dict(
        work=base["work"],
        pack=base["pack"],
        mode="read_only",
        view="review",
        task={k: task[k] for k in REVIEW_TASK_FIELDS if k in task},
        related=related,
        repo_details=[slim_resource(ws, store.work, ws.resource(alias, store.work)) for alias in task["repos"]],
    )
    for k in ("personal_rules", "pack_rules", "work_rules"):
        if k in base:
            out[k] = base[k]
    raw_body = (task.get("body") or "").strip()
    if raw_body:
        # 盲审禁止回退调用 task show，任务正文必须完整直出以免遗漏尾部强约束。
        out["body"] = raw_body
        out["body_truncated"] = False
    allowed_skill_names = set()
    for ext in registry.cli_extensions():
        enrich = ext.get("enrich_context")
        if enrich:
            enrich(store, ws, args, task, out)
        allowed_skill_names.update(ext.get("review_skill_names") or ())
    if allowed_skill_names:
        review_skills = [s for s in base.get("skills", ()) if s["name"] in allowed_skill_names]
        if review_skills:
            out["skills"] = review_skills
    return out


def brief_with_match(doc, work):
    item = brief(registry.apply_view(doc, work))
    if "_match_in" in doc:
        item["match_in"] = doc["_match_in"]
    if doc.get("_match_snippet"):
        item["snippet"] = doc["_match_snippet"]
    return item


def _find_context_references(store, kinds, *, repo=None, topic=None, limit=8, exclude_ids=()):
    excluded = set(exclude_ids)
    scored = []
    seen = set()
    query_text = text(topic) if topic is not None else None
    inactive = CLOSED | {"reference", "deferred"}
    has_more = False
    for k in kinds:
        if k not in ("task", "plan", "issue", "case", "idea"):
            continue
        if k == "case":
            rows = store.find(k, status="published", exclude_ids=excluded, repo=repo,
                              query=query_text, limit=limit + 1, offset=0,
                              include_history=False, with_match_info=bool(query_text))
        else:
            rows = store.find(k, exclude_statuses=inactive, exclude_ids=excluded, repo=repo,
                              query=query_text, limit=limit + 1, offset=0,
                              include_history=False, with_match_info=bool(query_text))
        if len(rows) > limit:
            has_more = True
            rows = rows[:limit]
        for row in rows:
            uid = row["id"]
            if uid in seen:
                continue
            seen.add(uid)
            scored.append((row.get("_match_score", 0), row.get("updated") or "", uid, brief_with_match(row, store.work)))
    scored.sort(key=lambda item: item[2])
    scored.sort(key=lambda item: item[1], reverse=True)
    if query_text:
        scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) > limit:
        has_more = True
    return [item[3] for item in scored[:limit]], has_more


def validate_context_args(args, work):
    require(0 < args.limit <= 20, "--limit 必须在 1 到 20 之间。")
    for key, label in (("task", "--task"), ("resource", "--resource"), ("topic", "--topic")):
        val = getattr(args, key, None)
        if val is not None:
            require(isinstance(val, str) and bool(val.strip()), f"{label} 不能为空。")
    return registry.workflow_for(work)


def _history_search_hint(work_name, *, repo=None, topic=None):
    parts = ["./wf", "--work", work_name, "search"]
    if repo:
        parts.extend(["--repo", repo])
    if topic and topic.strip():
        parts.extend(["--query", shlex.quote(topic.strip())])
    return " ".join(parts)


def assemble_context(store, ws, a):
    wf = validate_context_args(a, store.work)
    work_name = store.work["name"]
    missing = []
    ref_kinds = tuple(e for e in ("task", "plan", "issue", "case", "idea") if e in wf.entities)
    if a.view == "review":
        require(a.task is not None, "--view review 必须配合 --task（或 WF_TASK）使用。")
        task = registry.apply_view(store.get(a.task, "task"), store.work)
        return review_view_payload(store, ws, task, a)
    if a.task is not None:
        task = registry.apply_view(store.get(a.task, "task"), store.work)
        ctx = task_context_payload(store, ws, task, a)
        ctx["mode"] = "read_only"
        res_alias = None
        if a.resource is not None:
            res = ws.resource(a.resource, store.work)
            res_alias = res["alias"]
            ctx["focused_resource"] = slim_resource(ws, store.work, res)
        if a.topic is not None:
            exclude = {task["id"], *(ref.split("@")[0] for ref in task.get("links", []))}
            refs, has_more = _find_context_references(store, ref_kinds, repo=res_alias, topic=a.topic,
                                                      limit=a.limit, exclude_ids=exclude)
            ctx["references"] = refs
            ctx["references_scope"] = "active_only"
            ctx["references_has_more"] = has_more
            ctx["history_search_hint"] = _history_search_hint(work_name, repo=res_alias, topic=a.topic)
            if not refs:
                all_refs, _ = _find_context_references(store, ref_kinds, repo=res_alias, topic=a.topic,
                                                       limit=1, exclude_ids=())
                missing.append("no_additional_references" if all_refs else "no_matching_active_references")
        if "work_rules" not in ctx:
            missing.append("no_work_rules")
        ctx["missing"] = missing
        return ctx

    res_alias = None
    if a.resource is not None:
        raw_res = [ws.resource(a.resource, store.work)]
        res_alias = raw_res[0]["alias"]
    else:
        raw_res = ws.resources(store.work)
    resources = [slim_resource(ws, store.work, entry) for entry in raw_res]
    references, has_more = _find_context_references(store, ref_kinds, repo=res_alias, topic=a.topic, limit=a.limit)
    out = base_context_payload(ws, store.work)
    out.update(
        mode="read_only",
        resources=resources,
        references=references,
        references_scope="active_only",
        references_has_more=has_more,
        history_search_hint=_history_search_hint(work_name, repo=res_alias, topic=a.topic),
    )
    if a.topic is not None and not references:
        missing.append("no_matching_active_references")
    if "work_rules" not in out:
        missing.append("no_work_rules")
    out["missing"] = missing
    return out
