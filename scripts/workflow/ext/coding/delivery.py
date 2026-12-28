"""把业务仓门禁结果关联到 Task。执行外部命令期间不持有 Home Repo 锁。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from copy import deepcopy
from uuid import uuid4

from . import levels, operations
from ... import dag, diagnostics, packs, registry
from ...core import (CLOSED, ROOT, Error, brief, digest, locked, now, read,
                     require, safe)
from ...store import opened
from ...workspace import Workspace


def git(tree, *args):
    p = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, *args],
        capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
    )
    if p.returncode:
        detail = diagnostics.sanitize_stderr(p.stderr)
        raise Error("UNAVAILABLE", f"git 执行失败（exit={p.returncode}）：{detail or '无法核对工作树、分支或远端基线。'}",
                    git_exit=p.returncode, detail=detail)
    return p.stdout


def effective_base_ref(work, repo):
    return packs.effective_base_ref(work, repo)


def _resolve_base_sha(tree, base_ref, target_branch=None):
    p = subprocess.run(
        ["git", "--no-optional-locks", "-C", tree, "rev-parse", "--verify", "--quiet", base_ref + "^{commit}"],
        capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
    )
    if p.returncode != 0 or not p.stdout.strip():
        if target_branch:
            raise Error(
                "INCOMPLETE",
                f"远端跟踪分支 origin/{target_branch} 不存在，无法确定自治基线，请先创建并 fetch 该目标分支。",
                details={"reason": "TARGET_BRANCH_MISSING"},
            )
        detail = diagnostics.sanitize_stderr(p.stderr)
        raise Error("UNAVAILABLE", f"无法解析远端基线 {base_ref}：{detail or '请先同步远端分支。'}",
                    git_exit=p.returncode, detail=detail)
    return p.stdout.decode().strip()


def policy_digest(work, alias):
    rules = levels.paths(work, alias)
    wf = packs.resolve_workflow(work)
    if wf.autonomy.mode == "closed-loop":
        return digest([rules, wf.autonomy.mode, wf.autonomy.target_branch])
    return digest(rules)


def review_snapshot(work, ws, task, tree_specs):
    """独立读取各仓工作树已提交版本与基线，允许先审后测或与门禁并行。"""
    repos = task["repos"]
    multi = len(repos) > 1
    paths = {}
    for spec in tree_specs:
        if multi:
            alias, sep, raw = spec.partition("=")
            require(sep and alias in repos and raw and alias not in paths,
                    "跨仓审查请为每个仓库指定一次 --tree ALIAS=PATH。")
        else:
            if "=" in spec and spec.partition("=")[0] in repos:
                alias, _, raw = spec.partition("=")
            else:
                alias, raw = repos[0], spec
            require(alias not in paths and raw, "工作树参数重复或无效。")
        paths[alias] = raw
    require(set(paths) == set(repos), "审查范围必须覆盖任务的全部仓库。")
    commits, baselines, scope, branches = {}, {}, {}, {}
    repo_file_counts, ancestor_prev_commits = {}, {}
    risks = set()
    last_commits = task.get("_last_reviewed_commits")
    if not isinstance(last_commits, dict):
        cr_prev = task.get("code_review")
        last_commits = cr_prev.get("commits") if isinstance(cr_prev, dict) and isinstance(cr_prev.get("commits"), dict) else {}
    for alias in sorted(repos):
        repo = ws.repo(alias, work)
        require(repo["mode"] == "active", "参考仓不能加入交付审查。", "READ_ONLY")
        tree = operations.tree_path(paths[alias], repo, preview=False)
        dirty = git(tree, "status", "--porcelain=v1", "-uall", "--ignore-submodules=none")
        require(not dirty, "审查工作树不干净，请先提交改动。", "INCOMPLETE")
        base_ref, target_branch = effective_base_ref(work, repo)
        base = _resolve_base_sha(tree, base_ref, target_branch)
        rev_lines = git(
            tree, "rev-parse", "HEAD", "--symbolic-full-name", "HEAD",
        ).decode().splitlines()
        require(len(rev_lines) == 2 and rev_lines[1].startswith("refs/heads/"),
                "请使用本地分支进行代码审查。", "UNAVAILABLE")
        sha, branch = rev_lines[0].strip(), rev_lines[1].strip().removeprefix("refs/heads/")
        require(branch_of(task, alias) in (None, branch), "任务绑定了另一分支。", "CONFLICT")
        names = git(tree, "diff", "--no-renames", "--name-only", "-z", base + "..." + sha, "--")
        changed_files = [os.fsdecode(n) for n in names.split(b"\0") if n]
        rules = levels.paths(work, alias)
        risks.update(levels.detected(rules, changed_files))
        repo_file_counts[alias] = len(changed_files)
        prev_sha = last_commits.get(alias)
        if isinstance(prev_sha, str) and prev_sha and prev_sha != sha:
            p_anc = subprocess.run(
                ["git", "--no-optional-locks", "-C", tree, "merge-base", "--is-ancestor", prev_sha, sha],
                capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
            )
            if p_anc.returncode == 0:
                ancestor_prev_commits[alias] = prev_sha
        commits[alias] = sha
        baselines[alias] = base
        scope[alias] = policy_digest(work, alias)
        branches[alias] = branch
    return dict(repos=sorted(repos), commits=commits, baselines=baselines, scope=scope,
                branches=branches, risks=sorted(risks),
                repo_file_counts=repo_file_counts, ancestor_prev_commits=ancestor_prev_commits)


def branch_of(task, alias):
    return task.get("branches", {}).get(alias) or task.get("branch")


def resolve(store, alias, branch, task_id, *, testing):
    if task_id:
        doc = store.get(task_id, "task")
    else:
        options = [d for d in store.find("task", repo=alias)
                   if (testing or levels.supports_gate(registry.task_type_for(d, store.work))) and d["status"] not in CLOSED]
        exact = [d for d in options if branch and branch_of(d, alias) == branch]
        require(len(exact) == 1, "请指定 --task 或 WF_TASK，或先用 task create 登记任务分支。",
                "AMBIGUOUS" if exact else "TASK_REQUIRED", candidates=[brief(t) for t in exact or options[:10]])
        doc = exact[0]
    require((testing or levels.supports_gate(registry.task_type_for(doc, store.work))) and doc["status"] not in CLOSED and alias in doc["repos"],
            "需要包含该仓库的活跃任务，工作树创建和门禁需要交付类型。", "TASK_REQUIRED")
    require(not branch or branch_of(doc, alias) in (None, branch), "任务绑定了另一分支。", "CONFLICT")
    return doc


def bind(doc, alias, branch):
    doc.setdefault("branches", {})[alias] = branch
    if len(doc["repos"]) == 1:
        doc["branch"] = branch


def save(store, old, doc):
    if doc != old:
        doc.update(rev=old["rev"] + 1, updated=now())
        store.write(doc, old)
    return doc


def prepare(a, ws, work, repo, tree):
    """按显式任务或唯一分支定位，绝不按同仓唯一任务猜测归属。"""
    alias = repo["alias"]
    branch = a.target if a.action == "add" else None
    risks, pin = [], {}
    if not a.dry_run and tree:
        branch = git(tree, "symbolic-ref", "--short", "HEAD").decode().strip()
        if a.action == "run":
            base_ref, target_branch = effective_base_ref(work, repo)
            base = _resolve_base_sha(tree, base_ref, target_branch)
            sha = git(tree, "rev-parse", "HEAD").decode().strip()
            names = git(tree, "diff", "--no-renames", "--name-only", "-z", base + "..." + sha, "--")
            rules = levels.paths(work, alias)
            risks = levels.detected(rules, [os.fsdecode(n) for n in names.split(b"\0") if n])
            pin = dict(sha=sha, base=base, policy=policy_digest(work, alias))
    with locked(), opened(work, ws.repos(work), [], preview=True) as store:
        old = resolve(store, alias, branch, a.task, testing=a.group == "env")
        doc = deepcopy(levels.view(old, work))
        if (a.group == "worktree" and a.action == "add") or (a.group == "gate" and a.action in ("run", "push", "land")):
            dag.require_dependencies_done(store, doc, operation=a.group, action=a.action)
        if a.action == "run":
            levels.validate_review_cli_args(a, allow_resolve=False)
            if a.review is not None:
                require(levels.supports_review(registry.task_type_for(doc, work)),
                        "当前任务类型未启用代码审查门禁。", "INCOMPLETE")
                others = set(doc["repos"]) - {alias}
                other_complete = all(
                    isinstance((doc.get(k) or {}).get(r), str) and bool((doc.get(k) or {}).get(r))
                    for r in others for k in ("commits", "baselines", "policies")
                )
                require(other_complete, "请在其余仓库均已有完整门禁快照后，在最后一个仓库的门禁上补录审查结论。")
            levels.classify(doc, risks=risks, work=work)
            if not a.dry_run and doc.get("blocker") and packs.resolve_workflow(work).autonomy.mode == "closed-loop":
                reason = "REWORK_LIMIT_FUSED" if levels.rework_limit_warning(doc, work=work) else "TASK_BLOCKED"
                raise Error(
                    "INCOMPLETE",
                    f"任务存在未解除阻塞（{doc['blocker']}），closed-loop 禁止继续自动运行门禁；请先向用户汇报，经人工拍板解除阻塞（task advance --blocker ''）后再继续。",
                    operation="gate", action="run", details={"reason": reason},
                )
            if getattr(a, "unit_only", False):
                import gate as gate_mod
                light_phases = gate_mod._light_phases(repo)
                if not light_phases or doc.get("level") != "light":
                    if not a.dry_run and doc != old:
                        save(store, old, doc)
                    msg = (
                        f"仅 light 级任务允许 --unit-only 门禁；当前任务为 {doc.get('level')} 级，请运行完整门禁。"
                        if light_phases else
                        f"仓库 {alias} 未配置 lightTestPhases，不支持 --unit-only 门禁，请运行完整门禁。"
                    )
                    raise Error("INCOMPLETE", msg, operation="gate", action="run", repo=alias, level=doc.get("level"))
            if a.review is not None and not a.dry_run and pin:
                preview_binding = dict(
                    repos=sorted(doc["repos"]),
                    commits={**{r: doc["commits"][r] for r in set(doc["repos"]) - {alias}}, alias: pin["sha"]},
                    baselines={**{r: doc["baselines"][r] for r in set(doc["repos"]) - {alias}}, alias: pin["base"]},
                    scope={**{r: doc["policies"][r] for r in set(doc["repos"]) - {alias}}, alias: pin["policy"]},
                )
                levels.review(
                    deepcopy(doc), a.review, snapshot=preview_binding, work=work,
                    reviewer_id=a.reviewer, review_of=a.review_of,
                )
            # 冻结凭据允许删除工作树，因此不能靠本机回执缺失判断重测失败。
            # 先持久化重测状态，异常退出或未成功关联摘要时也不放行。
            if not a.dry_run and alias in doc.get("gates", {}):
                doc.setdefault("gate_rechecks", {})[alias] = dict(started=now(), status="pending")
            # 命中风险立即升级，测试失败也不回退。
            if not a.dry_run and doc != old:
                save(store, old, doc)
        if a.action == "land":
            wf = packs.resolve_workflow(work)
            require(wf.autonomy.mode == "closed-loop",
                    "仅 autonomy.mode=closed-loop 的 Work 允许执行 gate land。", "INVALID_STATE")
            packs.validate_autonomy_repos(wf, ws.repos(work))
            target_branch = wf.autonomy.target_branch
            require(isinstance(target_branch, str) and bool(target_branch) and target_branch != repo["defaultBranch"],
                    f"autonomy.target_branch 无效或等于默认分支 {repo['defaultBranch']}。", "INVALID_DATA")
            tspec = registry.task_type_for(doc, work)
            require(doc.get("type") == "delivery" and levels.supports_gate(tspec) and levels.supports_review(tspec),
                    "gate land 仅支持活跃的 delivery 任务。", "TASK_REQUIRED")
            require(
                "production_observation" not in (doc.get("risk_factors") or ()) and doc.get("status") != "observing",
                "携带 production_observation 风险或处于生产观察期的任务禁止使用 gate land 自动合入，请走人工确认流程。",
                "INVALID_STATE",
                level=doc.get("level"), risk_factors=doc.get("risk_factors", []),
            )
            pin["target_branch"] = target_branch
        if a.action == "push":
            push_target = getattr(a, "target", None) or branch
            if push_target == repo["defaultBranch"]:
                raise Error(
                    "INCOMPLETE",
                    f"禁止通过 gate push 推送至默认分支：{repo['defaultBranch']}。",
                    operation="gate", action="push", details={"reason": "DEFAULT_BRANCH_PROTECTED"},
                )
        if a.action in ("push", "land"):
            require(not doc.get("gate_rechecks"), "存在未通过的门禁重测。", "INCOMPLETE")
            if doc.get("blocker"):
                reason = "REWORK_LIMIT_FUSED" if levels.rework_limit_warning(doc, work=work) else "TASK_BLOCKED"
                raise Error(
                    "INCOMPLETE",
                    f"任务存在未解除阻塞：{doc['blocker']}",
                    operation="gate", action=a.action, details={"reason": reason},
                )
            req_override = max(levels.required_review_rounds(doc, work), 1) if a.action == "land" else None
            ev = levels.evaluate_review(doc, work=work, required_override=req_override)
            require(ev["ready"], levels.review_error_message(ev), "INCOMPLETE",
                    code_review=levels.review_progress(ev))
        if a.action in ("check", "push", "land"):
            uid = doc.get("gates", {}).get(alias)
            require(uid, "当前任务没有该仓库的测试摘要。", "INCOMPLETE")
            proof = store.get(uid, "verify")
            pin["time"] = proof["executed"]
            if a.action == "land":
                pin["sha"] = proof["candidate"]
                if proof.get("baseline"):
                    pin["base"] = proof["baseline"]
            require(proof["policy"] == policy_digest(work, alias), "风险规则或自治目标已变更，请重跑门禁。", "INCOMPLETE")
    return doc, branch, pin


def mark_recheck_failed(work, task, alias):
    attempt = task.get("gate_rechecks", {}).get(alias)
    if not attempt:
        return
    with locked():
        ws = Workspace()
        require(ws.works.get(work["name"]) == work, "工作空间配置发生变化。", "CONFLICT")
        with opened(work, ws.repos(work), [], preview=True) as store:
            old = store.get(task["id"], "task")
            if old["status"] in CLOSED or old.get("gate_rechecks", {}).get(alias) != attempt:
                return
            doc = deepcopy(old)
            doc["gate_rechecks"][alias]["status"] = "failed"
            save(store, old, doc)


def candidate_for(repos, commits, *, partial=False):
    """组合候选允许门禁逐仓累积，部署时必须覆盖全部仓库。"""
    if not commits or not isinstance(commits, dict) or not set(commits) <= set(repos):
        return None
    if not partial and set(commits) != set(repos):
        return None
    return commits[repos[0]] if len(repos) == 1 else "build-" + digest(commits)[:16]


def _can_merge_concurrent(old, task, alias, branch, review, updating_gate, work=None, pin=None):
    """允许 Gate 执行期间与互不冲突的并发更新（如独立审查或其他仓门禁）安全合并。"""
    if old["status"] in CLOSED or not levels.supports_gate(registry.task_type_for(old, work)):
        return False
    if old["repos"] != task["repos"] or alias not in old["repos"]:
        return False
    if branch_of(old, alias) not in (None, branch):
        return False
    if (old.get("gates") or {}).get(alias) != (task.get("gates") or {}).get(alias):
        return False
    if (old.get("commits") or {}).get(alias) != (task.get("commits") or {}).get(alias):
        return False
    if old.get("deployment") != task.get("deployment"):
        # 同一部署的其他仓可先刷新门禁引用，不能跨部署合并。
        dep = old.get("deployment")
        if not dep or not task.get("deployment") or dict(task["deployment"], gates=dep["gates"]) != dep:
            return False
    if updating_gate:
        if old.get("candidate_reset") != task.get("candidate_reset"):
            return False
        if old.get("gate_rechecks", {}).get(alias) != task.get("gate_rechecks", {}).get(alias):
            return False
        if not set(task.get("gates", {})) <= set(old.get("gates", {})):
            return False
        if pin is not None and pin.get("sha"):
            # 仅当当前门禁自身目标已被并发更新取代，或并发审查指向了本仓的不同提交时判定冲突；
            # 允许同版本并发审查、跨仓并行门禁正常合并。
            old_cr = old.get("code_review")
            if (old_cr != task.get("code_review") and isinstance(old_cr, dict)
                    and isinstance(old_cr.get("commits"), dict)
                    and old_cr["commits"].get(alias) not in (None, pin["sha"])):
                return False
            prospective_commits = dict(old.get("commits") or {}, **{alias: pin["sha"]})
            prospective_baselines = dict(old.get("baselines") or {}, **{alias: pin.get("base")})
            prospective_policies = dict(old.get("policies") or {}, **{alias: pin.get("policy")})
            repos = sorted(old["repos"])
            if (set(prospective_commits) == set(repos)
                    and all(isinstance(prospective_baselines.get(r), str) and prospective_baselines[r] for r in repos)
                    and all(isinstance(prospective_policies.get(r), str) and prospective_policies[r] for r in repos)):
                prospective_binding = dict(
                    repos=repos, commits=prospective_commits,
                    baselines=prospective_baselines, scope=prospective_policies,
                )
                if levels._is_snapshot_retired(old, prospective_binding, levels._work_name(work)):
                    return False
        if old.get("candidate") != task.get("candidate"):
            commits = old.get("commits", {})
            if (not commits or commits == task.get("commits") or set(commits) != set(old.get("gates", {}))
                    or old.get("candidate") != candidate_for(old["repos"], commits, partial=True)):
                return False
        if old["status"] != task["status"] and old["status"] == "implementing":
            return False
    if review is not None:
        for key in ("commits", "baselines", "policies", "gates", "level", "risk_factors", "code_review"):
            if old.get(key) != task.get(key):
                return False
    return True


def _verifying_stage_for(doc, work):
    spec = registry.task_type_for(doc, work)
    if "active" in spec.stages and spec.stages["active"].allow_complete:
        return "active"
    if "verifying" in spec.stages:
        return "verifying"
    for sname, sspec in spec.stages.items():
        if sspec.allow_complete and sname != "observing":
            return sname
    return doc["status"]


def attach(work, task, repo, branch, tree, pin, result, review, *, reviewer_id=None, review_of=None, args=None):
    """先落不可变摘要，再发布引用。冲突或中断时，游离摘要不能单独放行。"""
    alias = repo["alias"]
    with locked():
        ws = Workspace()
        require(ws.works.get(work["name"]) == work and ws.repo(alias, work) == repo,
                "执行期间工作空间配置发生变化。", "CONFLICT")
        with opened(work, ws.repos(work), [], preview=True) as store:
            old = store.get(task["id"], "task")
            if old["rev"] != task["rev"]:
                require(_can_merge_concurrent(old, task, alias, branch, review, tree is not None, work=work, pin=pin),
                        "执行期间任务发生了冲突变更，请使用当前修订号重试。", "CONFLICT", current_rev=old["rev"])
            doc = deepcopy(levels.view(old, work))
            bind(doc, alias, branch)
            if tree is not None:
                require(result["sha"] == pin["sha"], "测试期间版本变化。", "CONFLICT")
                key = hashlib.sha256(os.fsencode(tree)).hexdigest()
                uid = "VER-" + uuid4().hex[:12]
                prev_commits = dict(doc.get("commits") or {})
                prev_baseline = (doc.get("baselines") or {}).get(alias)
                prev_policy = (doc.get("policies") or {}).get(alias)
                try:
                    prev_binding = levels.review_binding(doc, None)
                except Error:
                    prev_binding = None
                gates = doc.setdefault("gates", {})
                gates[alias] = uid
                versions = doc.setdefault("commits", {})
                versions[alias] = result["sha"]
                doc.setdefault("baselines", {})[alias] = pin["base"]
                doc.setdefault("policies", {})[alias] = pin["policy"]
                review_invalidated = False
                if set(versions) == set(doc["repos"]):
                    try:
                        cur_binding = levels.review_binding(doc, None)
                    except Error:
                        cur_binding = None
                    if cur_binding is not None:
                        if prev_binding is not None and not levels._same_snapshot_fields(prev_binding, cur_binding):
                            levels.record_prior_binding(doc, levels.review_binding_id(work["name"], doc, prev_binding))
                            if versions != prev_commits:
                                levels.mark_superseded_commits(doc, prev_commits)
                            if old.get("code_review") is not None and review is None:
                                review_invalidated = True
                        levels.reactivate_if_retired(doc, cur_binding, work=work)
                candidate = candidate_for(doc["repos"], versions, partial=True)
                require(candidate, "门禁提交与任务范围不一致。", "INVALID_DATA")
                if doc.get("gate_rechecks"):
                    doc["gate_rechecks"].pop(alias, None)
                    if not doc["gate_rechecks"]:
                        del doc["gate_rechecks"]
                dep = doc.get("deployment")
                invalidated = ["code_review"] if review_invalidated else []
                if doc["status"] == "observing" and isinstance(dep, dict):
                    same_scope = (result["sha"] == (dep.get("tested_commits") or {}).get(alias)
                                  and prev_baseline == pin["base"] and prev_policy == pin["policy"])
                    if same_scope:
                        # 观察期对同提交同基线同策略重跑门禁：刷新门禁引用，保留生产合并 candidate 与观察窗口
                        dep.setdefault("gates", {})[alias] = uid
                        for rev_obj in (dep.get("code_review"), doc.get("code_review")):
                            if isinstance(rev_obj, dict) and "commits" not in rev_obj and isinstance(rev_obj.get("gates"), dict):
                                rev_obj["gates"][alias] = uid
                    else:
                        if doc.pop("deployment", None) is not None:
                            invalidated.append("deployment")
                        doc.update(candidate=candidate, acceptance_rev=doc["acceptance_rev"] + 1)
                        invalidated.append("acceptance_rev")
                else:
                    if doc.pop("deployment", None) is not None:
                        invalidated.append("deployment")
                    if doc.get("candidate") != candidate:
                        doc.update(candidate=candidate, acceptance_rev=doc["acceptance_rev"] + 1)
                        invalidated.append("acceptance_rev")
                    if doc["status"] != "observing":
                        doc["status"] = _verifying_stage_for(doc, work)
                if invalidated:
                    result["invalidated"] = invalidated
                if review is not None:
                    gate_snap = dict(
                        repos=sorted(doc["repos"]),
                        commits={r: doc["commits"][r] for r in sorted(doc["repos"])},
                        baselines={r: doc["baselines"][r] for r in sorted(doc["repos"])},
                        scope={r: doc["policies"][r] for r in sorted(doc["repos"])},
                    )
                    levels.review(doc, review, snapshot=gate_snap, work=work,
                                  reviewer_id=reviewer_id, review_of=review_of)
                    if args is not None:
                        args._review_rework_rounds = levels.rework_rounds(doc)
                        if review == "blocked":
                            rework_warn = levels.apply_rework_fuse(doc, work=work)
                            if rework_warn:
                                args._review_limit_reached = True
                                args._review_warning = rework_warn
                stamp = now()
                summary = dict(kind="verify", id=uid, rev=1, schema=1, created=stamp, updated=stamp,
                               title=f"{alias} · Gate · {result['sha'][:12]}", body="", source="gate",
                               task=doc["id"], links=[doc["id"]], repos=[alias], env="local", status="pass",
                               candidate=result["sha"], baseline=pin["base"], policy=pin["policy"],
                               gate_key=key, branch=branch, passed=result["passed"], executed=result["time"],
                               runner="gate", config=None, dataset=None, acceptance_rev=doc["acceptance_rev"],
                               results={}, baseline_results={}, suite=None, window=None, supersedes=None)
                store.write(summary)
                result["verify"] = uid
            result["task"] = brief(save(store, old, doc))


def local_receipt(work, run):
    key = run["gate_key"]
    require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "门禁索引无效。")
    return json.loads(read(ROOT / ".local/test-gates" / work["name"] / (key + ".json")))


def _merged_receipt_valid(work, repo, doc, run, receipt):
    """原 worktree 已被清理时，仅当收据完整匹配且已测 SHA 与基线均已合入有效远端基线才放行。"""
    import gate as gate_mod
    import project as project_mod
    if repo.get("mode") != "active":
        return False
    phases = repo.get("testPhases")
    if receipt.get("tier") == "light":
        light = gate_mod._light_phases(repo)
        if doc.get("level") != "light" or not light:
            return False
        phases = light
    if not isinstance(phases, list) or not phases or not gate_mod.valid_counts(run.get("passed"), phases):
        return False
    state = receipt.get("state")
    if not isinstance(state, dict):
        return False
    tree_str = state.get("tree")
    if not isinstance(tree_str, str) or hashlib.sha256(os.fsencode(tree_str)).hexdigest() != run["gate_key"]:
        return False
    if (receipt.get("task") != doc["id"]
            or receipt.get("time") != run["executed"]
            or receipt.get("passed") != run["passed"]
            or receipt.get("base") != run["baseline"]
            or state.get("repo") != repo["name"]
            or state.get("sha") != run["candidate"]
            or state.get("branch") != run["branch"]):
        return False
    runner = safe(ROOT / "work" / work["name"] / "env" / repo["name"] / "local/test.sh")
    if not runner.is_file() or state.get("runner") != gate_mod.runner_digest(runner):
        return False
    repo_path = Path(repo["path"]).resolve()
    if not repo_path.is_dir():
        return False
    urls = gate_mod.git(repo_path, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or project_mod.remote_id(urls[0]) != project_mod.remote_id(repo["remote"]):
        return False
    base_ref, _ = effective_base_ref(work, repo)
    return (gate_mod.is_ancestor(repo_path, run["candidate"], base_ref)
            and gate_mod.is_ancestor(repo_path, run["baseline"], base_ref))


def live_checks(work, doc, runs):
    """只校验活动交付的当前门禁，不重跑测试；原 worktree 已删且已合入主干时在主仓核验。"""
    import gate as gate_mod
    ws = Workspace()
    gate_script = safe(ROOT / "scripts/gate.py")
    same_gate_script = (
        gate_script.resolve() == Path(gate_mod.__file__).resolve()
        or (gate_script.is_file() and gate_script.read_bytes() == Path(gate_mod.__file__).read_bytes())
    )
    valid = set()
    for alias, run in runs:
        try:
            receipt = local_receipt(work, run)
            tree_str = receipt["state"]["tree"]
            if not Path(tree_str).exists():
                repo = ws.repo(alias, work)
                if _merged_receipt_valid(work, repo, doc, run, receipt):
                    valid.add(run["id"])
                continue
            if same_gate_script:
                repo = ws.repo(alias, work)
                runner = safe(ROOT / "work" / work["name"] / "env" / repo["name"] / "local/test.sh")
                folder = ROOT / ".local/test-gates" / work["name"]
                state, proof = gate_mod.check_receipt(
                    repo, Path(tree_str), runner, folder,
                    task=doc["id"], expected_time=run["executed"], expected_branch=run["branch"],
                    expected_level=doc.get("level"),
                )
                if (state["sha"], proof["time"], proof["passed"]) == (run["candidate"], run["executed"], run["passed"]):
                    valid.add(run["id"])
            else:
                env = dict(os.environ, WF_WORK=work["name"], WF_SUMMARY="1", WF_GATE_TASK=doc["id"],
                           WF_GATE_TIME=run["executed"], WF_GATE_BRANCH=run["branch"],
                           WF_GATE_LEVEL=doc.get("level") or "standard")
                cmd = [sys.executable, "-B", gate_script, "check", alias, tree_str]
                p = subprocess.run(cmd, cwd=ROOT, capture_output=True, env=env)
                if not p.returncode:
                    proof = json.loads(p.stdout)
                    if (proof["sha"], proof["time"], proof["passed"]) == (run["candidate"], run["executed"], run["passed"]):
                        valid.add(run["id"])
        except (Error, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
            continue
    return valid


def _dep_snapshot(repos, commits, gates, runs):
    baselines, scope = {}, {}
    for alias in repos:
        run = runs[alias]
        base, pol = run.get("baseline"), run.get("policy")
        if not isinstance(base, str) or not base or not isinstance(pol, str) or not pol:
            return None
        baselines[alias] = base
        scope[alias] = pol
    return dict(repos=sorted(repos), commits=dict(commits), baselines=baselines, scope=scope, gates=dict(gates))


def _review_matches_legacy_dep(repos, commits, gates, runs, review):
    if not levels._is_legacy_review(review) or review.get("verdict") != "pass":
        return False
    if "commits" in review:
        if review.get("repos") != sorted(repos) or review.get("commits") != commits:
            return False
        baselines = review.get("baselines")
        scope = review.get("scope")
        if not isinstance(baselines, dict) or not isinstance(scope, dict):
            return False
        for alias in repos:
            run = runs[alias]
            if (run.get("baseline") is not None and baselines.get(alias) != run.get("baseline")) or (
                    run.get("policy") is not None and scope.get(alias) != run.get("policy")):
                return False
        return True
    return isinstance(review.get("gates"), dict) and review.get("gates") == gates


def deployment_snapshot(store, doc):
    """从已冻结部署及其门禁记录推导规范审查快照（用于跨机只读评估）。"""
    dep = doc.get("deployment")
    if not isinstance(dep, dict):
        return None
    repos = doc.get("repos") or []
    gates = dep.get("gates") or {}
    commits = dep.get("tested_commits") or {}
    if not repos or set(gates) != set(repos) or set(commits) != set(repos):
        return None
    runs = {}
    for alias in repos:
        try:
            runs[alias] = store.get(gates[alias], "verify")
        except Error:
            return None
    snap = _dep_snapshot(repos, commits, gates, runs)
    if snap is None:
        return None
    snap["level"] = levels.view(doc, store.work).get("level")
    return snap


def has_verified_deployment(store, doc):
    """核验观察阶段固定下来的交付凭据与部署元数据，不依赖原开发工作树。"""
    dep = doc.get("deployment")
    if doc["status"] not in ("observing", "done") or not isinstance(dep, dict):
        return False
    try:
        from ... import evidence
        if (not dep.get("version") or not dep.get("source") or not dep.get("tested_candidate")
                or doc.get("candidate") != dep["version"]):
            return False
        evidence.moment(dep["at"])
        if dep["version"] != dep["tested_candidate"] and not dep.get("note"):
            return False
        repos = doc["repos"]
        gates = dep.get("gates") or {}
        commits = dep.get("tested_commits") or {}
        if (set(gates) != set(repos) or doc.get("gates") != gates or
                candidate_for(repos, commits) != dep["tested_candidate"]):
            return False
        import gate as gate_mod
        repos_by_alias = {r["alias"]: r for r in getattr(store, "repos", ()) if r.get("alias")}
        runs = {}
        for alias in repos:
            run = store.get(gates[alias], "verify")
            if (run["task"] != doc["id"] or run["repos"] != [alias] or run["source"] != "gate"
                    or run["status"] != "pass" or run["candidate"] != commits[alias]):
                return False
            repo_cfg = repos_by_alias.get(alias)
            if isinstance(repo_cfg, dict) and isinstance(repo_cfg.get("testPhases"), list) and repo_cfg["testPhases"]:
                if not gate_mod.valid_counts(run.get("passed"), repo_cfg["testPhases"]):
                    return False
            runs[alias] = run
        schema = dep.get("review_schema")
        effective_level = levels.view(doc, store.work).get("level")
        if schema == 2:
            dep_snap = _dep_snapshot(repos, commits, gates, runs)
            dep_cr = dep.get("code_review")
            if (dep_snap is None or not isinstance(dep_cr, dict)
                    or type(dep_cr.get("required")) is not int or dep_cr["required"] < 1):
                return False
            frozen_req = dep_cr["required"]
            target_snap = dict(dep_snap, level=effective_level)
            dep_ev = levels.evaluate_review(
                doc, work=store.work, current=dep_cr, target_snapshot=target_snap,
                required_override=frozen_req, allow_legacy_frozen=False, allow_required_field=True,
            )
            if not dep_ev["ready"]:
                return False
            latest = doc.get("code_review")
            if latest is not None:
                latest_ev = levels.evaluate_review(
                    doc, work=store.work, current=latest, target_snapshot=target_snap,
                    required_override=frozen_req, allow_legacy_frozen=False,
                )
                if not latest_ev["ready"]:
                    return False
            return True
        if schema is not None:
            return False
        # 仅已存在的旧版单结论冻结部署走兼容只读分支；新格式或缺项不可回退。
        if not _review_matches_legacy_dep(repos, commits, gates, runs, dep.get("code_review")):
            return False
        latest = doc.get("code_review")
        if latest is not None:
            if levels._is_legacy_review(latest):
                if not _review_matches_legacy_dep(repos, commits, gates, runs, latest):
                    return False
            else:
                dep_snap = _dep_snapshot(repos, commits, gates, runs)
                if dep_snap is None:
                    return False
                latest_ev = levels.evaluate_review(
                    doc, work=store.work, current=latest, target_snapshot=dict(dep_snap, level=doc.get("level")),
                    allow_legacy_frozen=False,
                )
                if not latest_ev["ready"]:
                    return False
        return True
    except (Error, OSError, ValueError, KeyError, TypeError):
        return False


def check_gates(store, doc, gaps):
    for alias, attempt in (doc.get("gate_rechecks") or {}).items():
        if isinstance(attempt, dict):
            gaps.append(alias + (":failed_gate" if attempt.get("status") == "failed" else ":pending_gate"))
    if doc["status"] in ("observing", "done") and doc.get("deployment") is not None:
        latest = doc.get("code_review")
        dep = doc.get("deployment")
        if latest is not None:
            frozen_req = None
            if (isinstance(dep, dict) and dep.get("review_schema") == 2
                    and isinstance(dep.get("code_review"), dict)
                    and type(dep["code_review"].get("required")) is int
                    and dep["code_review"]["required"] >= 1):
                frozen_req = dep["code_review"]["required"]
            latest_ev = levels.evaluate_review(
                doc, work=store.work, current=latest,
                required_override=frozen_req, allow_legacy_frozen=(isinstance(dep, dict) and dep.get("review_schema") is None),
            )
            if latest_ev["gap"] in ("blocked_code_review", "invalid_code_review"):
                gaps.append(latest_ev["gap"])
                return
        if not has_verified_deployment(store, doc):
            gaps.append("invalid_deployment_proof")
        return
    for alias in (doc.get("repos") or ()):
        uid = (doc.get("gates") or {}).get(alias)
        if not uid:
            gaps.append(alias + ":missing_gate")
            continue
        try:
            run = store.get(uid, "verify")
            baseline = doc.get("baselines", {}).get(alias)
            valid = (run["task"] == doc["id"] and run["repos"] == [alias] and run["source"] == "gate"
                     and run["candidate"] == doc["commits"][alias] and run["status"] == "pass"
                     and run["branch"] == branch_of(doc, alias)
                     and (baseline is None or run.get("baseline") == baseline))
            if doc["status"] not in CLOSED:
                receipt = local_receipt(store.work, run)
                if receipt.get("tier") == "light":
                    import gate as gate_mod
                    repo_cfg = next((r for r in getattr(store, "repos", ()) if r.get("alias") == alias), None)
                    tier_ok = doc.get("level") == "light" and bool(repo_cfg and gate_mod._light_phases(repo_cfg))
                else:
                    tier_ok = True
                valid = (valid and tier_ok and (store.live_gates is None or uid in store.live_gates)
                         and run["policy"] == policy_digest(store.work, alias)
                         and receipt["time"] == run["executed"])
        except (Error, OSError, ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            gaps.append(alias + ":stale_gate")


def check(store, doc, gaps):
    check_gates(store, doc, gaps)
    if doc["status"] in ("observing", "done") and doc.get("deployment") is not None:
        return
    gap = levels.review_gap(doc, work=store.work)
    if gap:
        gaps.append(gap)
