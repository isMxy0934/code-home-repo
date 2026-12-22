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
from ... import diagnostics, registry
from ...core import (CLOSED, ROOT, Error, brief, digest, locked, now, read,
                     require, safe)
from ...store import opened
from ...workspace import Workspace


def git(tree, *args):
    p = subprocess.run(["git", "--no-optional-locks", "-C", tree, *args], capture_output=True)
    if p.returncode:
        detail = diagnostics.sanitize_stderr(p.stderr)
        raise Error("UNAVAILABLE", f"git 执行失败（exit={p.returncode}）：{detail or '无法核对工作树、分支或远端基线。'}",
                    git_exit=p.returncode, detail=detail)
    return p.stdout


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
    risks = set()
    for alias in sorted(repos):
        repo = ws.repo(alias, work)
        require(repo["mode"] == "active", "参考仓不能加入交付审查。", "READ_ONLY")
        tree = operations.tree_path(paths[alias], repo, preview=False)
        dirty = git(tree, "status", "--porcelain=v1", "-uall", "--ignore-submodules=none")
        require(not dirty, "审查工作树不干净，请先提交改动。", "INCOMPLETE")
        branch = git(tree, "symbolic-ref", "--short", "HEAD").decode().strip()
        require(branch_of(task, alias) in (None, branch), "任务绑定了另一分支。", "CONFLICT")
        base = git(tree, "rev-parse", "refs/remotes/origin/" + repo["defaultBranch"]).decode().strip()
        sha = git(tree, "rev-parse", "HEAD").decode().strip()
        names = git(tree, "diff", "--no-renames", "--name-only", "-z", base + "..." + sha, "--")
        rules = levels.paths(work, alias)
        risks.update(levels.detected(rules, [os.fsdecode(n) for n in names.split(b"\0") if n]))
        commits[alias] = sha
        baselines[alias] = base
        scope[alias] = digest(rules)
        branches[alias] = branch
    return dict(repos=sorted(repos), commits=commits, baselines=baselines, scope=scope,
                branches=branches, risks=sorted(risks))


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
            base = git(tree, "rev-parse", "refs/remotes/origin/" + repo["defaultBranch"]).decode().strip()
            sha = git(tree, "rev-parse", "HEAD").decode().strip()
            names = git(tree, "diff", "--no-renames", "--name-only", "-z", base + "..." + sha, "--")
            rules = levels.paths(work, alias)
            risks = levels.detected(rules, [os.fsdecode(n) for n in names.split(b"\0") if n])
            pin = dict(sha=sha, base=base, policy=digest(rules))
    with locked(), opened(work, ws.repos(work), [], preview=True) as store:
        old = resolve(store, alias, branch, a.task, testing=a.group == "env")
        doc = deepcopy(levels.view(old, work))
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
        if a.action == "push":
            require(not doc.get("gate_rechecks"), "存在未通过的门禁重测。", "INCOMPLETE")
            require(not doc.get("blocker"), "任务存在未解除阻塞。", "INCOMPLETE")
            ev = levels.evaluate_review(doc, work=work)
            require(ev["ready"], levels.review_error_message(ev), "INCOMPLETE",
                    code_review=levels.review_progress(ev))
        if a.action in ("check", "push"):
            uid = doc.get("gates", {}).get(alias)
            require(uid, "当前任务没有该仓库的测试摘要。", "INCOMPLETE")
            proof = store.get(uid, "verify")
            pin["time"] = proof["executed"]
            require(proof["policy"] == digest(levels.paths(work, alias)), "风险规则已变更，请重跑门禁。", "INCOMPLETE")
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


def attach(work, task, repo, branch, tree, pin, result, review, *, reviewer_id=None, review_of=None):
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
                        levels.reactivate_if_retired(doc, cur_binding, work=work)
                candidate = candidate_for(doc["repos"], versions, partial=True)
                require(candidate, "门禁提交与任务范围不一致。", "INVALID_DATA")
                if doc.get("gate_rechecks"):
                    doc["gate_rechecks"].pop(alias, None)
                    if not doc["gate_rechecks"]:
                        del doc["gate_rechecks"]
                dep = doc.get("deployment")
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
                        doc.pop("deployment", None)
                        doc.update(candidate=candidate, acceptance_rev=doc["acceptance_rev"] + 1)
                else:
                    doc.pop("deployment", None)
                    if doc.get("candidate") != candidate:
                        doc.update(candidate=candidate, acceptance_rev=doc["acceptance_rev"] + 1)
                    if doc["status"] != "observing":
                        doc["status"] = _verifying_stage_for(doc, work)
                if review is not None:
                    gate_snap = dict(
                        repos=sorted(doc["repos"]),
                        commits={r: doc["commits"][r] for r in sorted(doc["repos"])},
                        baselines={r: doc["baselines"][r] for r in sorted(doc["repos"])},
                        scope={r: doc["policies"][r] for r in sorted(doc["repos"])},
                    )
                    levels.review(doc, review, snapshot=gate_snap, work=work,
                                  reviewer_id=reviewer_id, review_of=review_of)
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


def live_checks(work, doc, runs):
    """只校验活动交付的当前门禁，不重跑测试。"""
    valid = set()
    for alias, run in runs:
        try:
            receipt = local_receipt(work, run)
            env = dict(os.environ, WF_WORK=work["name"], WF_SUMMARY="1", WF_GATE_TASK=doc["id"],
                       WF_GATE_TIME=run["executed"], WF_GATE_BRANCH=run["branch"])
            cmd = [sys.executable, "-B", safe(ROOT / "scripts/gate.py"), "check", alias, receipt["state"]["tree"]]
            p = subprocess.run(cmd, cwd=ROOT, capture_output=True, env=env)
            if not p.returncode:
                proof = json.loads(p.stdout)
                if (proof["sha"], proof["time"], proof["passed"]) == (run["candidate"], run["executed"], run["passed"]):
                    valid.add(run["id"])
        except (Error, OSError, ValueError, KeyError, TypeError):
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
        runs = {}
        for alias in repos:
            run = store.get(gates[alias], "verify")
            if (run["task"] != doc["id"] or run["repos"] != [alias] or run["source"] != "gate"
                    or run["status"] != "pass" or run["candidate"] != commits[alias]):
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
    for alias, attempt in doc.get("gate_rechecks", {}).items():
        gaps.append(alias + (":failed_gate" if attempt["status"] == "failed" else ":pending_gate"))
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
    for alias in doc["repos"]:
        uid = doc.get("gates", {}).get(alias)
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
                valid = (valid and (store.live_gates is None or uid in store.live_gates) and run["policy"] == digest(levels.paths(store.work, alias))
                         and local_receipt(store.work, run)["time"] == run["executed"])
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
