"""Coding 领域扩展入口：通过微内核注册表挂接全部研发专属门禁、探针、生命周期与 CLI 能力。"""
from collections import namedtuple
from copy import deepcopy

from . import delivery, diagnostics as coding_diag, levels, operations as coding_ops
from ... import diagnostics, evidence, registry
from ...core import CLOSED, Error, now, require, text

CODING_IMMUTABLE_CREATE_GUARDS = frozenset(("requires_resource", "requires_active_git_resource"))
CODING_IMMUTABLE_CREATE_PREPARE = frozenset(("classify_coding_risk", "apply_acceptance"))
CODING_IMMUTABLE_COMPLETE_GUARDS = frozenset(("no_blocker", "git_gate", "code_review"))

ReviewProbe = namedtuple("ReviewProbe", "work task trees")
GateProbe = namedtuple("GateProbe", "work doc runs")

_REGISTERED = False


def _guard_requires_active_git_resource(ctx):
    active = {r["alias"] for r in ctx["store"].repos if r["mode"] == "active"}
    require(set(ctx["repos"]) <= active, "参考仓不能加入交付范围。", "READ_ONLY")


def _guard_git_gate(ctx):
    store, task, gaps, req_set = ctx["store"], ctx["doc"], ctx["gaps"], ctx["req_set"]
    delivery.check_gates(store, task, gaps)
    if "acceptance" in req_set and task.get("default_acceptance"):
        gaps.append("missing_acceptance")
    results = evidence.ensure_results(ctx)
    required = task["cases"]
    # 临时追加的检查不要求单独签收，但同一版本最近一次未通过时仍阻止交付。
    seen = set(required)
    for run in results:
        for ref, outcome in run["results"].items():
            if ref not in seen and outcome["status"] != "pass":
                gaps.append(ref + ":" + outcome["status"])
            seen.add(ref)
    evidence.ensure_links(ctx)
    if "cross_repo_case" in req_set and not ctx["state"]["joint_case"]:
        gaps.append("missing_cross_repo_case")
    if "deployment" in req_set and not task.get("deployment"):
        gaps.append("missing_deployment")
    if "production_window" in req_set:
        if task["env"] != "prod" or task["status"] not in ("observing", "done"):
            gaps.append("not_observing_production")
        if not ctx["state"]["has_window"]:
            gaps.append("missing_production_window")
    if "confirmed_plan" in req_set:
        evidence.check_confirmed_plan_guard(ctx)
    evidence.check_cases_guard(ctx, require_cases="case" in req_set)


def _guard_code_review(ctx):
    task, gaps, work, spec = ctx["doc"], ctx["gaps"], ctx["work"], ctx["spec"]
    if task["status"] in ("observing", "done") and task.get("deployment") is not None:
        dep = task["deployment"]
        dep_valid = delivery.has_verified_deployment(ctx["store"], task)
        dep_target = delivery.deployment_snapshot(ctx["store"], task)
        if isinstance(dep, dict) and dep.get("review_schema") == 2 and isinstance(dep.get("code_review"), dict):
            frozen_req = dep["code_review"].get("required")
            req_override = frozen_req if type(frozen_req) is int and frozen_req >= 1 else None
            ev = levels.evaluate_review(
                task, work=work, spec=spec,
                current=task.get("code_review") if task.get("code_review") is not None else dep.get("code_review"),
                target_snapshot=dep_target,
                required_override=req_override, allow_required_field=(task.get("code_review") is None),
            )
            if not dep_valid:
                ev = dict(ev, ready=False)
            ctx["state"]["extras"]["code_review"] = levels.review_progress(ev)
        else:
            ev = levels.evaluate_review(
                task, work=work, spec=spec,
                current=task.get("code_review") if task.get("code_review") is not None else (dep.get("code_review") if isinstance(dep, dict) else None),
                target_snapshot=dep_target,
                allow_legacy_frozen=dep_valid,
            )
            if not dep_valid:
                ev = dict(ev, ready=False)
            ctx["state"]["extras"]["code_review"] = levels.review_progress(ev)
        return
    if task["status"] == "done" and task.get("deployment") is None:
        ev = levels.evaluate_review(task, work=work, spec=spec, allow_legacy_frozen=True)
        ctx["state"]["extras"]["code_review"] = levels.review_progress(ev)
        if ev["gap"]:
            gaps.append(ev["gap"])
        return
    ev = levels.evaluate_review(task, work=work, spec=spec)
    ctx["state"]["extras"]["code_review"] = levels.review_progress(ev)
    if ev["gap"]:
        gaps.append(ev["gap"])


def _prepare_classify_coding_risk(ctx):
    a = ctx["args"]
    levels.classify(ctx["doc"], getattr(a, "level", None), getattr(a, "risk", ()), work=ctx["work"])


def _validate_coding_workflow(spec):
    if spec.pack != "coding":
        return
    require("delivery" in spec.task_types, "coding Pack 必须保留 delivery 任务类型。", "INVALID_DATA")
    tspec = spec.task_types["delivery"]
    missing_create = sorted(CODING_IMMUTABLE_CREATE_GUARDS - set(tspec.create_guards))
    missing_prep = sorted(CODING_IMMUTABLE_CREATE_PREPARE - set(tspec.create_prepare))
    missing_complete = sorted(CODING_IMMUTABLE_COMPLETE_GUARDS - set(tspec.complete_guards))
    missing = missing_create + missing_prep + missing_complete
    require(not missing, f"不允许削弱 coding/delivery 的核心门禁：{', '.join(missing)}。", "INVALID_DATA")
    require(tspec.requires_resource, "不允许削弱 coding/delivery 的核心仓库资源要求。", "INVALID_DATA")


def _on_check(phase, ctx):
    spec = ctx["spec"]
    if phase == "init":
        if levels.uses_coding_risk(spec):
            ctx["state"]["stage_gap_code"] = "not_verifying"
    elif phase == "after_guards":
        task, gaps, warnings = ctx["doc"], ctx["gaps"], ctx["state"]["warnings"]
        if task["status"] in CLOSED:
            return
        if any(g.endswith(":stale_gate") for g in gaps):
            warnings.append("部分仓库门禁凭据已过期（提交、基线或风险规则已变更），需重新执行门禁。")
        if any(g.endswith(":failed_gate") or g.endswith(":pending_gate") for g in gaps):
            warnings.append("存在失败或未完成的门禁重测，不能沿用历史测试通过结论。")
        if "invalid_deployment_proof" in gaps:
            warnings.append("冻结部署凭据校验未通过，不能跳过门禁或代码审查。")
        if "invalid_code_review" in gaps:
            warnings.append("代码审查记录损坏或存在冲突字段，禁止放行。")
        elif "blocked_code_review" in gaps:
            warnings.append("当前快照存在未解决的代码审查阻塞，优先于历史通过或交接备注。")
        elif "missing_code_review" in gaps and task.get("code_review") is not None:
            cr = task.get("code_review")
            cr_info = ctx["state"]["extras"].get("code_review") or {}
            if levels._is_legacy_review(cr) and cr.get("verdict") == "pass":
                warnings.append("历史单结论代码审查缺少独立会话标识，计为 0 轮，需按当前配置重新审查。")
            elif cr_info.get("passed", 0) > 0:
                warnings.append(f"当前快照已通过 {cr_info['passed']}/{cr_info['required']} 轮独立审查，仍需新的独立审查者补齐剩余轮次。")
            else:
                warnings.append("历史代码审查对应的提交、基线、验收范围或风险等级已过期，需按最新 review_target 重新审查。")
        cr_state = ctx["state"]["extras"].get("code_review") or {}
        if not cr_state.get("ready"):
            rework_warn = levels.rework_limit_warning(task, work=ctx["work"], spec=spec)
            if rework_warn and rework_warn not in warnings:
                warnings.append(rework_warn)


def _on_extend_repos(store, doc, added, spec):
    if levels.supports_gate(spec):
        active = {r["alias"] for r in store.repos if r["mode"] == "active"}
        require(set(added) <= active, "参考仓不能加入交付范围。", "READ_ONLY")
        doc["candidate"] = None
        doc.pop("code_review", None)
        if doc.pop("deployment", None):
            doc["acceptance_rev"] += 1


def _on_advance(phase, ctx):
    store, doc, a, spec = ctx["store"], ctx["doc"], ctx["args"], ctx["spec"]
    if phase == "before_artifact":
        require(not levels.supports_gate(spec), "代码交付任务由门禁绑定 Git 版本，不支持 --artifact。")
        return
    if phase == "before_stage":
        target_stage = spec.resolve_stage_name(a.stage) if a.stage else None
        if target_stage != "observing" and doc.get("deployment"):
            dep = doc.pop("deployment")
            restored = delivery.candidate_for(doc["repos"], doc.get("commits")) or dep.get("tested_candidate")
            doc["candidate"] = restored
            doc["acceptance_rev"] += 1
        return
    if phase == "on_env_change":
        if doc.pop("deployment", None):
            doc["candidate"] = delivery.candidate_for(doc["repos"], doc.get("commits")) or doc.get("candidate")
        return
    if phase == "on_candidate_reset":
        if doc.get("code_review") is not None and levels.evaluate_review(doc, work=store.work)["gap"] in ("blocked_code_review", "invalid_code_review"):
            raise Error("INVALID_STATE", "存在未解除或损坏的代码审查阻塞，禁止通过 --candidate 重置清空审查与返工记录。")
        if doc.get("gate_rechecks"):
            raise Error("INVALID_STATE", "存在未完成的门禁重测，禁止通过 --candidate 重置清空。")
        for key in ("code_review", "gates", "commits", "baselines", "policies",
                    "deployment", "gate_rechecks", "_prior_review_bindings", "_superseded_commits",
                    "_last_reviewed_commits"):
            doc.pop(key, None)
        return
    if phase == "after_stage":
        levels.classify(doc, getattr(a, "level", None), getattr(a, "risk", ()), getattr(a, "reason", None), work=store.work)
        return
    if phase == "after_fields":
        snapshot = getattr(a, "_review_snapshot", None)
        waive_target = getattr(a, "waive_review", None)
        if snapshot is not None:
            for alias, branch in snapshot["branches"].items():
                delivery.bind(doc, alias, branch)
            levels.classify(doc, risks=snapshot["risks"], work=store.work)
            if waive_target is not None:
                levels.waive_review(
                    doc, waive_target, snapshot=snapshot, work=store.work,
                    review_of=getattr(a, "review_of", None),
                    decision=getattr(a, "decision", None),
                )
            else:
                levels.review(
                    doc, getattr(a, "review", None), snapshot=snapshot, work=store.work,
                    reviewer_id=getattr(a, "reviewer", None),
                    review_of=getattr(a, "review_of", None),
                    resolve_review=getattr(a, "resolve_review", None),
                    decision=getattr(a, "decision", None),
                )
        else:
            if waive_target is not None:
                levels.waive_review(
                    doc, waive_target, work=store.work,
                    review_of=getattr(a, "review_of", None),
                    decision=getattr(a, "decision", None),
                )
            else:
                levels.review(
                    doc, getattr(a, "review", None), work=store.work,
                    reviewer_id=getattr(a, "reviewer", None),
                    review_of=getattr(a, "review_of", None),
                    resolve_review=getattr(a, "resolve_review", None),
                    decision=getattr(a, "decision", None),
                )
        if getattr(a, "review", None) is not None or waive_target is not None:
            a._review_rework_rounds = levels.rework_rounds(doc, work=store.work)
            if getattr(a, "review", None) == "blocked":
                rework_warn = levels.apply_rework_fuse(doc, work=store.work, spec=spec)
                if rework_warn:
                    a._review_limit_reached = True
                    if rework_warn not in store.warnings:
                        store.warnings.append(rework_warn)
        if any(getattr(a, k, None) is not None for k in ("deployed_at", "deploy_version", "deploy_source", "deploy_note")):
            require(levels.supports_deployment(spec) and doc["status"] == "observing" and doc["env"] == "prod",
                    "固定部署事实须在交付任务的 prod/observing 阶段执行。", "INVALID_STATE")
            require(a.deployed_at and a.deploy_source, "固定部署事实必须同时提供 --deployed-at 与 --deploy-source。")
            deployed_at = evidence.moment(a.deployed_at).isoformat()
            source = text(a.deploy_source, 512)
            note = text(a.deploy_note, 1024) if a.deploy_note is not None else None
            cur_ev = levels.evaluate_review(doc, work=store.work, spec=spec)
            require(cur_ev["gap"] not in ("blocked_code_review", "invalid_code_review"),
                    "存在阻塞或损坏的代码审查，不能固定或沿用部署凭据。", "INCOMPLETE")
            require(not doc.get("gate_rechecks"), "门禁重测未通过，不能更新部署凭据。", "INCOMPLETE")
            prev_dep = doc.get("deployment")
            prev_valid = delivery.has_verified_deployment(store, doc)
            cand_for_compare = prev_dep["tested_candidate"] if prev_valid else (
                delivery.candidate_for(doc["repos"], doc.get("commits")) or doc.get("candidate")
            )
            deploy_version = evidence.label(a.deploy_version, field="deploy_version") if a.deploy_version else cand_for_compare
            same_deploy = (
                prev_valid
                and prev_dep is not None
                and prev_dep.get("version") == deploy_version
                and evidence.moment(prev_dep["at"]) == evidence.moment(deployed_at)
                and prev_dep.get("source") == source
                and prev_dep.get("note") == note
            )
            if same_deploy:
                tested_candidate = prev_dep["tested_candidate"]
                tested_commits = dict(prev_dep["tested_commits"])
                base_gates = dict(prev_dep["gates"])
                base_review = deepcopy(prev_dep["code_review"])
                review_schema = prev_dep.get("review_schema")
            elif prev_valid:
                # 同一受测版本的新部署/重部署：可沿用已验证门禁与受测提交，但代码审查必须按当前最新配置重新核验。
                dep_target = delivery.deployment_snapshot(store, doc)
                recheck_ev = levels.evaluate_review(doc, work=store.work, spec=spec, target_snapshot=dep_target)
                require(recheck_ev["ready"], levels.review_error_message(recheck_ev),
                        "INCOMPLETE", gaps=[recheck_ev["gap"]] if recheck_ev["gap"] else [],
                        code_review=levels.review_progress(recheck_ev))
                tested_candidate = prev_dep["tested_candidate"]
                tested_commits = dict(prev_dep["tested_commits"])
                base_gates = dict(prev_dep["gates"])
                base_review = deepcopy(doc.get("code_review"))
                if isinstance(base_review, dict):
                    base_review["required"] = levels.required_review_rounds(doc, store.work, spec=spec)
                review_schema = 2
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
                if isinstance(base_review, dict):
                    base_review["required"] = levels.required_review_rounds(doc, store.work, spec=spec)
                review_schema = 2
            deploy_version = evidence.label(a.deploy_version, field="deploy_version") if a.deploy_version else tested_candidate
            if deploy_version != tested_candidate:
                require(note, "部署版本与受测版本不一致时，必须通过 --deploy-note 说明映射依据。")
            new_dep = dict(version=deploy_version, at=deployed_at, source=source, note=note,
                           tested_candidate=tested_candidate, tested_commits=tested_commits,
                           gates=base_gates, code_review=base_review, verified_at=now())
            if review_schema is not None:
                new_dep["review_schema"] = review_schema
            if not same_deploy:
                doc["deployment"] = new_dep
                doc["candidate"] = deploy_version
                doc["acceptance_rev"] += 1


def _on_complete(store, doc, args, spec):
    levels.review(
        doc, getattr(args, "review", None), work=store.work,
        reviewer_id=getattr(args, "reviewer", None),
        review_of=getattr(args, "review_of", None),
    )
    if getattr(args, "review", None) is not None:
        args._review_rework_rounds = levels.rework_rounds(doc)


def _on_doctor(work):
    levels.paths(work, None)


def _is_resolving_task(wf, tspec):
    if any(levels.supports_gate(spec) for spec in wf.task_types.values()):
        return levels.supports_gate(tspec)
    return None


def _register_task_flags(create_p, advance_p, complete_p):
    create_p.add_argument("--level", choices=levels.LEVELS, help="未指定时按风险判断")
    create_p.add_argument("--risk", choices=levels.RISKS, action="append", default=[])
    complete_p.add_argument("--review", choices=["pass"], help="本次审查无阻塞")
    complete_p.add_argument("--reviewer", help="独立审查会话标识（配合 --review 必填）")
    complete_p.add_argument("--review-of", help="派发审查时的目标 binding_id（配合 --review 必填）")
    advance_p.add_argument("--level", choices=levels.LEVELS)
    advance_p.add_argument("--risk", choices=levels.RISKS, action="append", default=[])
    advance_p.add_argument("--reason", help="人工降级依据")
    advance_p.add_argument("--review", choices=["pass", "blocked"], help="绑定当前各仓版本与基线的代码审查结论")
    advance_p.add_argument("--reviewer", help="独立审查会话标识（配合 --review 必填）")
    advance_p.add_argument("--review-of", help="派发审查时的目标 binding_id（配合 --review 必填）")
    advance_p.add_argument("--resolve-review", help="复核同版本误报阻塞的审查者 ID，须配新独立会话 pass 与 --decision")
    advance_p.add_argument("--waive-review", help="仅 supervised 模式：经 Owner 确认后显式豁免同版本误报阻塞的审查者 ID，须配 --review-of 与 --decision")
    advance_p.add_argument("--tree", action="append", default=[], metavar="[ALIAS=]PATH",
                           help="配合 --review 或 --waive-review 指定已提交的工作树（跨仓传 ALIAS=PATH），允许先审后测")
    advance_p.add_argument("--deployed-at", help="实际部署时间（带时区 ISO 8601），用于观察阶段解耦开发工作树")
    advance_p.add_argument("--deploy-version", help="实际部署版本或合并 SHA，默认等于受测候选版本")
    advance_p.add_argument("--deploy-source", help="可核验的部署来源标识（如 PR/CI 构建号）")
    advance_p.add_argument("--deploy-note", help="部署版本与受测版本不一致时的对应依据说明")


def _register_context_flags(context_p):
    context_p.add_argument("--tree", action="append", default=[], metavar="[ALIAS=]PATH",
                           help="配合 --task 探测已提交工作树并计算待审目标 review_target（只读）")


def _enrich_context(store, ws, args, task, ctx):
    spec = registry.task_type_for(task, store.work)
    is_review_view = getattr(args, "view", "default") == "review" if args is not None else False
    if not levels.supports_review(spec):
        return
    if task["status"] in CLOSED:
        if is_review_view:
            ctx["review_target_status"] = "task_closed"
            ctx["review_target_hint"] = (
                "该任务已结束（非活跃态），无待审目标；如需回溯复核特定提交，请向发起方索取工作树路径（--tree）或明确 commit range。"
                "盲审严禁回退调用普通 context / task show / task check。"
            )
        return
    snapshot = getattr(args, "_review_snapshot", None) if args is not None else None
    target = levels.review_target(task, work=store.work, snapshot=snapshot, spec=spec,
                                  include_progress=not is_review_view)
    if target is not None:
        ctx["review_target"] = target
        if is_review_view:
            ctx["review_target_status"] = "ready"
        else:
            if target.get("rework_limit_reached") and not target.get("ready"):
                rework_warn = levels.rework_limit_warning(task, work=store.work, spec=spec)
                if rework_warn:
                    if rework_warn not in store.warnings:
                        store.warnings.append(rework_warn)
                    if isinstance(ctx.get("check"), dict):
                        cwarns = ctx["check"].setdefault("evidence_warnings", [])
                        if rework_warn not in cwarns:
                            cwarns.append(rework_warn)
            if isinstance(snapshot, dict) and isinstance(snapshot.get("repo_file_counts"), dict):
                prev_map = target.get("prev_commits") or {}
                for alias, count in sorted(snapshot["repo_file_counts"].items()):
                    if alias not in prev_map and count > levels.LARGE_DIFF_FILE_THRESHOLD:
                        diff_warn = (
                            f"仓库 {alias} 待审变更达 {count} 个文件（>{levels.LARGE_DIFF_FILE_THRESHOLD}），"
                            "审查负担偏重；建议按可独立验证的垂直切片拆分交付。"
                        )
                        if diff_warn not in store.warnings:
                            store.warnings.append(diff_warn)
                        if isinstance(ctx.get("check"), dict):
                            cwarns = ctx["check"].setdefault("evidence_warnings", [])
                            if diff_warn not in cwarns:
                                cwarns.append(diff_warn)
        check_cr = (ctx.get("check") or {}).get("code_review")
        stored_cr = task.get("code_review")
        same_legacy_snap = (
            isinstance(stored_cr, dict)
            and stored_cr.get("level") == target.get("level")
            and levels._same_snapshot_fields(stored_cr, target)
            and levels._acceptance_digest_matches(
                task, stored_cr.get("acceptance_digest"), levels.review_scope_digest(task),
            )
        )
        if (snapshot is not None and isinstance(check_cr, dict) and check_cr.get("binding_id")
                and check_cr["binding_id"] != target["binding_id"] and not same_legacy_snap):
            warns = ctx["check"].setdefault("evidence_warnings", [])
            note = "当前 --tree 指向的待审版本与已存门禁/审查进度对应的版本不同，新版本须重新审查并重跑门禁。"
            if note not in warns:
                warns.append(note)
    elif task["status"] not in CLOSED:
        view_flag = " --view review" if is_review_view else ""
        if is_review_view:
            ctx["review_target_status"] = "missing_snapshot"
        extra_guard = " 盲审严禁回退调用普通 context / task show / task check。" if is_review_view else ""
        repos = task.get("repos") or ()
        tree_args = " ".join(f"--tree {r}=<PATH>" for r in repos) if len(repos) > 1 else "--tree <PATH>"
        ctx["review_target_hint"] = (
            f"尚无完整版本快照：请先完成全部仓库门禁，或运行 "
            f"./wf --work {store.work['name']} context --task {task['id']}{view_flag} {tree_args} 获取待审目标。{extra_guard}"
        )


def _has_deploy_args(args):
    return (args.group == "task" and args.action == "advance" and
            any(getattr(args, k, None) is not None for k in ("deployed_at", "deploy_version", "deploy_source", "deploy_note")))


def _gate_probe_key(task):
    return (task["id"], tuple(sorted((task.get("gates") or {}).items())))


def _gate_probe(store, ws, args, probe_state):
    from ... import records
    if getattr(args, "repo", None):
        args.repo = ws.resource(args.repo, store.work)["alias"]
    task = records.resolve_task(store, args)
    if (task["status"] in CLOSED or not task.get("gates")
            or not levels.supports_gate(registry.task_type_for(task, store.work))
            or delivery.has_verified_deployment(store, task)):
        return None
    if probe_state.get("gate_key") == _gate_probe_key(task) and "live_gates" in probe_state:
        return None
    runs = []
    for alias, key in task["gates"].items():
        try:
            runs.append((alias, store.get(key, "verify")))
        except Error:
            continue
    return GateProbe(store.work, task, runs)


def _probe(store, ws, args, kind, action, probe_state):
    work = store.work
    if kind == "task" and action == "advance":
        levels.validate_review_cli_args(args, allow_resolve=True, allow_waive=True)
    elif kind == "task" and action == "complete":
        levels.validate_review_cli_args(args, allow_resolve=False)
    if kind == "context" and getattr(args, "tree", None):
        require(getattr(args, "task", None), "--tree 仅在配合 --task（或 WF_TASK）查询待审目标时使用。")
        if getattr(args, "_review_snapshot", None) is None:
            task = levels.view(store.get(args.task, "task"), work)
            require(levels.supports_review(registry.task_type_for(task, work)),
                    "当前任务类型未启用代码审查门禁，不支持 --tree。", "INCOMPLETE")
            return ReviewProbe(work, task, list(args.tree))
    if kind == "task" and action == "advance" and getattr(args, "artifact", None):
        task = levels.view(store.get(args.id, "task"), work)
        require(task["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
        require(not levels.supports_gate(registry.task_type_for(task, work)),
                "代码交付任务由门禁绑定 Git 版本，不支持 --artifact。")
    if kind == "task" and action == "advance" and getattr(args, "tree", None):
        require(getattr(args, "review", None) is not None or getattr(args, "waive_review", None) is not None,
                "--tree 仅在配合 --review 或 --waive-review 登记代码审查时使用。")
        if getattr(args, "_review_snapshot", None) is None:
            task = levels.view(store.get(args.id, "task"), work)
            require(task["status"] not in CLOSED, "已结束任务不可修改。", "READ_ONLY")
            require(levels.supports_review(registry.task_type_for(task, work)), "当前任务类型未启用代码审查门禁。", "INCOMPLETE")
            if args.add_repo:
                added = [ws.repo(r, work)["alias"] for r in args.add_repo]
                task = dict(task, repos=list(dict.fromkeys(task["repos"] + added)))
            return ReviewProbe(work, task, list(args.tree))
    deploy_probe = _has_deploy_args(args)
    if (((kind == "task" and action in ("complete", "signoff", "check", "context", "summary"))
         or (kind == "context" and getattr(args, "task", None) and getattr(args, "view", "default") != "review")
         or deploy_probe) and not args.dry_run):
        pending = _gate_probe(store, ws, args, probe_state)
        if pending:
            return pending
        if "live_gates" in probe_state:
            store.live_gates = probe_state["live_gates"]
    return None


def _run_probe(probe, ws, args, probe_state):
    if isinstance(probe, ReviewProbe):
        args._review_snapshot = delivery.review_snapshot(probe.work, ws, probe.task, probe.trees)
        return True
    if isinstance(probe, GateProbe):
        probe_state["live_gates"] = delivery.live_checks(*probe)
        probe_state["gate_key"] = _gate_probe_key(probe.doc)
        return True
    return False


def _dry_run_warning(store, work, args, kind, action):
    if not args.dry_run:
        return None
    deploy_probe = _has_deploy_args(args)
    if action != "complete" and not deploy_probe:
        return None
    need_gate_warning = deploy_probe
    if not need_gate_warning and kind == "task" and action == "complete":
        try:
            t_preview = store.get(args.id, "task")
            need_gate_warning = levels.supports_gate(registry.task_type_for(t_preview, work))
        except Error:
            need_gate_warning = False
    if need_gate_warning:
        store.live_gates = None
        return "预览只核对已保存的凭据，实际操作时会重新核验工作树。"
    return None


def register():
    global _REGISTERED
    if _REGISTERED:
        return
    _REGISTERED = True

    registry.register_guard("requires_active_git_resource", _guard_requires_active_git_resource, scopes=("create",))
    registry.register_guard("git_gate", _guard_git_gate, scopes=("complete",))
    registry.register_guard(
        "code_review", _guard_code_review, scopes=("complete",),
        config_validator=levels.validate_code_review_config,
    )
    registry.register_prepare("classify_coding_risk", _prepare_classify_coding_risk)
    registry.register_extension(
        workflow_validator=_validate_coding_workflow,
        policy_provider=levels.policy_provider,
        view=levels.view,
        extend_repos=_on_extend_repos,
        advance=_on_advance,
        complete=_on_complete,
        check=_on_check,
        doctor=_on_doctor,
        issue_resolver=_is_resolving_task,
        cli=dict(
            name="coding",
            register_groups=coding_ops.register,
            register_task_flags=_register_task_flags,
            register_context_flags=_register_context_flags,
            enrich_context=_enrich_context,
            review_skill_names=("wf-code-review",),
            tree_flags=coding_ops.tree_flags,
            handles=coding_ops.handles,
            bound=coding_ops.bound,
            run=coding_ops.run,
            probe=_probe,
            run_probe=_run_probe,
            dry_run_warning=_dry_run_warning,
            rework_fuse_warning=lambda task, work: levels.rework_limit_warning(task, work=work),
        ),
    )
    diagnostics.register_explainer(coding_diag.explain_coding)
