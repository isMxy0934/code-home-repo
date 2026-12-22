"""Coding 领域风险分级与代码审查规则（作为 ext/coding 扩展挂接进微内核）。"""
from copy import deepcopy
from fnmatch import fnmatchcase
import re

from ... import registry
from ...core import Error, digest, require, text

LEVELS = ("light", "standard")
REVIEWER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
LEGACY_BLOCKED_REF = "legacy-blocked"
V2_REVIEW_KEYS = frozenset((
    "repos", "commits", "baselines", "scope", "level", "acceptance_digest",
    "binding_id", "reviews", "legacy_blocked",
))
V2_FROZEN_REVIEW_KEYS = V2_REVIEW_KEYS | frozenset(("required",))
RISKS = ("cross_repo", "database", "public_api", "auth", "critical_business",
         "performance", "reliability", "replay", "rollout", "production_observation", "explicit")
PLAN_RISKS = frozenset(RISKS) - {"cross_repo", "replay"}
DEFAULT_PATHS = {
    "database": ["*db/migration/*", "*db/v2Migration/*", "*migrations/*", "*.sql"],
    "public_api": ["*.proto", "*openapi*.yaml", "*openapi*.json", "*openapi*.yml"],
    "auth": ["*/auth/*", "*/security/*", "*Authorization*", "*Authentication*"],
    "reliability": ["*CircuitBreaker*", "*circuit-breaker*"],
}


def uses_coding_risk(spec):
    return spec.has_prepare("classify_coding_risk")


def supports_gate(spec):
    return spec.has_guard("git_gate")


def supports_review(spec):
    return spec.has_guard("code_review")


def supports_deployment(spec):
    return spec.has_guard("git_gate")


def supports_replay(spec):
    return uses_coding_risk(spec) and spec.has_guard("metric_pass") and not supports_gate(spec)


def paths(work, alias):
    config = work.get("risk_paths", {})
    require(isinstance(config, dict) and set(config) <= set(work["repos"]),
            "risk_paths 只能配置已关联的仓库。", "INVALID_DATA")
    rules = {k: list(v) for k, v in DEFAULT_PATHS.items()}
    for repo, extra in config.items():
        require(isinstance(extra, dict) and set(extra) <= set(RISKS), "风险类型无效。", "INVALID_DATA")
        for risk, globs in extra.items():
            require(isinstance(globs, list) and globs and all(
                isinstance(p, str) and p.strip() == p and 0 < len(p) <= 256 and not p.startswith("/")
                and ".." not in p.split("/") and "\0" not in p for p in globs),
                "风险路径需要非空的仓库相对路径模式。", "INVALID_DATA")
            if alias == repo:
                rules.setdefault(risk, []).extend(globs)
    return rules


def detected(rules, changed):
    return sorted(risk for risk, globs in rules.items()
                  if any(fnmatchcase("/" + path, pattern) or fnmatchcase(path, pattern)
                         for path in changed for pattern in globs))


def factors(task, work=None):
    risks = set(task.get("risk_factors", []))
    spec = registry.task_type_for(task, work)
    if not uses_coding_risk(spec):
        return risks
    if len(task["repos"]) > 1:
        risks.add("cross_repo")
    if supports_replay(spec):
        risks.add("replay")
    if task["env"] == "prod" or task["status"] == "observing":
        risks.add("production_observation")
    return risks


def classify(doc, requested=None, risks=(), reason=None, work=None):
    previous = doc.get("level")
    factors_now = factors(doc, work).union(risks)
    if requested == "light" and previous == "standard":
        require(not factors_now, "仍有高风险因素，不能降级。", "INVALID_STATE",
                risk_factors=sorted(factors_now))
        doc["decisions"].append("降级依据：" + text(reason, 1024))
    require(not reason or (requested == "light" and previous == "standard"), "仅人工降级时需要 --reason。")
    new_level = "standard" if factors_now else (requested or previous or "light")
    if previous and previous != new_level and requested is not None and not factors_now and doc.get("code_review") is not None:
        if work is not None and evaluate_review(doc, work=work)["gap"] in ("blocked_code_review", "invalid_code_review"):
            raise Error("INVALID_STATE", "存在未解除或损坏的代码审查阻塞，禁止通过手动切换风险等级清空审查记录。")
    doc["level"] = new_level
    doc["risk_factors"] = sorted(factors_now)
    if previous and previous != doc["level"]:
        # 等级影响签收要求，不改变本次测试事实，也不能解除已有阻塞。
        doc["scope_rev"] = doc.get("scope_rev", 0) + 1
        doc.pop("code_review", None)


def view(doc, work=None):
    """历史任务按已有事实展示等级，不重写已结束任务。"""
    if doc["kind"] == "task" and ("level" not in doc or factors(doc, work) != set(doc.get("risk_factors", []))):
        doc = dict(doc)
        spec = registry.task_type_for(doc, work)
        classify(doc, doc.get("level") or ("standard" if supports_gate(spec) else None), work=work)
    return doc


def validate_code_review_config(cfg, base_cfg=None, *, path="guard_config.code_review"):
    """校验 code_review 门禁参数：仅允许 rounds.{light,standard} 正整数且 Work 不得低于 Pack。"""
    require(isinstance(cfg, dict), f"{path} 缺失或必须是对象。", "INVALID_DATA")
    extra = sorted(set(cfg) - {"rounds"})
    require(not extra, f"{path} 包含未知参数：{', '.join(extra)}。", "INVALID_DATA")
    rounds = cfg.get("rounds")
    require(isinstance(rounds, dict), f"{path}.rounds 缺失或必须是对象。", "INVALID_DATA")
    missing = [lvl for lvl in LEVELS if lvl not in rounds]
    require(not missing, f"{path}.rounds 缺少等级配置：{', '.join(missing)}。", "INVALID_DATA")
    extra_lvl = sorted(set(rounds) - set(LEVELS))
    require(not extra_lvl, f"{path}.rounds 包含未知等级：{', '.join(extra_lvl)}。", "INVALID_DATA")
    for lvl in LEVELS:
        val = rounds[lvl]
        require(type(val) is int and val >= 1, f"{path}.rounds.{lvl} 必须是严格正整数（>= 1）。", "INVALID_DATA")
    if isinstance(base_cfg, dict) and isinstance(base_cfg.get("rounds"), dict):
        base_rounds = base_cfg["rounds"]
        for lvl in LEVELS:
            base_val = base_rounds.get(lvl)
            if type(base_val) is int:
                require(rounds[lvl] >= base_val,
                        f"{path}.rounds.{lvl} 不能从 {base_val} 降到 {rounds[lvl]}。", "INVALID_DATA")
    require(rounds["standard"] >= rounds["light"],
            f"{path}.rounds.standard ({rounds['standard']}) 不得小于 light ({rounds['light']})。", "INVALID_DATA")


def validate_reviewer_id(reviewer_id, label="--reviewer"):
    require(isinstance(reviewer_id, str) and bool(REVIEWER_ID_RE.fullmatch(reviewer_id)),
            f"{label} 格式无效（仅允许 1-128 位 ASCII 字母、数字和 ._:-）。")
    require(reviewer_id != LEGACY_BLOCKED_REF, f"{label} 不能使用保留引用 {LEGACY_BLOCKED_REF}。")
    return reviewer_id


def validate_review_of(binding_id):
    require(isinstance(binding_id, str) and bool(REVIEWER_ID_RE.fullmatch(binding_id)),
            "--review-of 必须提供有效的审查目标 binding_id。")
    return binding_id


def validate_resolve_target(target):
    require(isinstance(target, str) and (target == LEGACY_BLOCKED_REF or bool(REVIEWER_ID_RE.fullmatch(target))),
            "--resolve-review 格式无效。")
    return target


def validate_review_cli_args(args, *, allow_resolve=False):
    verdict = getattr(args, "review", None)
    reviewer = getattr(args, "reviewer", None)
    review_of = getattr(args, "review_of", None)
    resolve_review = getattr(args, "resolve_review", None) if allow_resolve else None
    if verdict is None:
        require(reviewer is None and review_of is None and resolve_review is None,
                "--reviewer、--review-of 与 --resolve-review 必须配合 --review 使用。")
        return
    require(reviewer is not None and review_of is not None,
            "登记代码审查结论必须同时提供 --reviewer <审查会话ID> 与 --review-of <binding_id>。")
    validate_reviewer_id(reviewer)
    validate_review_of(review_of)
    if resolve_review is not None:
        require(verdict == "pass", "--resolve-review 仅可配合 --review pass 使用。")
        validate_resolve_target(resolve_review)
        require(resolve_review != reviewer, "--resolve-review 不能指向当前审查者自身。")
        decision = getattr(args, "decision", None)
        require(isinstance(decision, str) and bool(decision.strip()),
                "使用 --resolve-review 复核同版阻塞时必须提供 --decision 说明复核理由。")


def required_review_rounds(task, work=None, *, spec=None):
    spec = registry.task_type_for(task, work) if spec is None else spec
    cfg = spec.guard_config.get("code_review")
    validate_code_review_config(cfg, path=f"task_types.{spec.name}.guard_config.code_review")
    lvl = task.get("level") or "light"
    require(lvl in LEVELS, f"未知任务风险等级：{lvl}。", "INVALID_DATA")
    return cfg["rounds"][lvl]


def _work_name(work):
    return work["name"] if isinstance(work, dict) and work.get("name") else ""


def review_binding(doc, snapshot=None):
    repos = sorted(doc["repos"])
    if snapshot is not None:
        require(sorted(snapshot["commits"]) == repos and sorted(snapshot["baselines"]) == repos
                and sorted(snapshot["scope"]) == repos, "审查范围必须覆盖任务的全部仓库。")
        return dict(repos=repos, commits={r: snapshot["commits"][r] for r in repos},
                    baselines={r: snapshot["baselines"][r] for r in repos},
                    scope={r: snapshot["scope"][r] for r in repos})
    commits = doc.get("commits") or {}
    baselines = doc.get("baselines") or {}
    policies = doc.get("policies") or {}
    if (set(commits) == set(repos) and set(baselines) == set(repos) and set(policies) == set(repos)
            and all(isinstance(commits[r], str) and commits[r]
                    and isinstance(baselines[r], str) and baselines[r]
                    and isinstance(policies[r], str) and policies[r] for r in repos)):
        return dict(repos=repos, commits={r: commits[r] for r in repos},
                    baselines={r: baselines[r] for r in repos}, scope={r: policies[r] for r in repos})
    raise Error("INCOMPLETE", "请先完成全部仓库门禁以建立完整版本快照，或通过 --tree 指定已提交的工作树进行审查。")


def review_scope_digest(doc):
    """对审查覆盖的验收条件与固定用例范围求摘要；普通进度/交接备注不纳入。"""
    return digest([
        (doc.get("acceptance") or "").strip(),
        sorted(doc.get("cases") or ()),
    ])


def review_binding_id(work_name, doc, binding, *, level=None, candidate_reset=None, acceptance_digest=None):
    repos = sorted(binding["repos"])
    reset = int(doc.get("candidate_reset") or 0) if candidate_reset is None else int(candidate_reset)
    lvl = (doc.get("level") or "light") if level is None else level
    acc_dig = review_scope_digest(doc) if acceptance_digest is None else acceptance_digest
    return digest([
        work_name or "",
        doc["id"],
        reset,
        lvl,
        acc_dig,
        repos,
        {r: binding["commits"][r] for r in repos},
        {r: binding["baselines"][r] for r in repos},
        {r: binding["scope"][r] for r in repos},
    ])


def commits_digest(commits):
    """对完整仓库提交映射求规范摘要，用于单向追踪已被取代的历史提交版本。"""
    if not isinstance(commits, dict) or not commits:
        return None
    repos = sorted(commits)
    if not all(isinstance(commits[r], str) and commits[r] for r in repos):
        return None
    return digest({r: commits[r] for r in repos})


def mark_superseded_commits(doc, commits):
    dig = commits_digest(commits)
    if not dig:
        return
    sup = list(doc.get("_superseded_commits") or ())
    if dig not in sup:
        sup.append(dig)
        doc["_superseded_commits"] = sup[-32:]


def _is_commit_superseded(doc, commits):
    dig = commits_digest(commits)
    return bool(dig and dig in (doc.get("_superseded_commits") or ()))


def unmark_superseded_commits(doc, commits):
    dig = commits_digest(commits)
    sup = doc.get("_superseded_commits")
    if dig and isinstance(sup, list) and dig in sup:
        sup = [x for x in sup if x != dig]
        if sup:
            doc["_superseded_commits"] = sup
        else:
            doc.pop("_superseded_commits", None)


def record_prior_binding(doc, bid):
    if not isinstance(bid, str) or not bid:
        return
    prior = list(doc.get("_prior_review_bindings") or ())
    if bid not in prior:
        prior.append(bid)
        doc["_prior_review_bindings"] = prior[-32:]


def _is_snapshot_retired(doc, binding, work_name, acc_dig=None):
    if _is_commit_superseded(doc, binding["commits"]):
        return True
    cur_bid = review_binding_id(work_name, doc, binding, acceptance_digest=acc_dig)
    return cur_bid in (doc.get("_prior_review_bindings") or ())


def reactivate_if_retired(doc, binding, work=None, *, stored_binding=None):
    """主动重新启用已被取代的历史版本时，递增 candidate_reset 生成新绑定并令旧审失效。"""
    work_name = _work_name(work)
    acc_dig = review_scope_digest(doc)
    if not _is_snapshot_retired(doc, binding, work_name, acc_dig):
        return False
    commits = binding["commits"]
    existing = doc.get("code_review")
    if isinstance(existing, dict) and not _is_legacy_review(existing):
        if isinstance(existing.get("binding_id"), str):
            record_prior_binding(doc, existing["binding_id"])
        if isinstance(existing.get("commits"), dict) and existing["commits"] != commits:
            mark_superseded_commits(doc, existing["commits"])
    if stored_binding is not None and not _same_snapshot_fields(stored_binding, binding):
        stored_bid = review_binding_id(work_name, doc, stored_binding, acceptance_digest=acc_dig)
        record_prior_binding(doc, stored_bid)
        if stored_binding.get("commits") != commits:
            mark_superseded_commits(doc, stored_binding["commits"])
    old_bid = review_binding_id(work_name, doc, binding, acceptance_digest=acc_dig)
    record_prior_binding(doc, old_bid)
    doc["candidate_reset"] = int(doc.get("candidate_reset") or 0) + 1
    unmark_superseded_commits(doc, commits)
    return True


def review_target(doc, work=None, *, snapshot=None, spec=None, include_progress=True):
    """计算可供派发与登记的规范审查目标；未启用 code_review 或缺少完整快照时返回 None。"""
    spec = registry.task_type_for(doc, work) if spec is None else spec
    if not supports_review(spec):
        return None
    work_name = _work_name(work)
    if snapshot is not None:
        preview_doc = deepcopy(view(doc, work))
        classify(preview_doc, risks=snapshot.get("risks", ()), work=work)
        binding = review_binding(preview_doc, snapshot)
        if _is_snapshot_retired(preview_doc, binding, work_name):
            preview_doc["candidate_reset"] = int(preview_doc.get("candidate_reset") or 0) + 1
        target_doc = preview_doc
    else:
        target_doc = view(doc, work)
        try:
            binding = review_binding(target_doc, None)
        except Error:
            return None
        if _is_snapshot_retired(target_doc, binding, work_name):
            return None
    bid = review_binding_id(work_name, target_doc, binding)
    req = required_review_rounds(target_doc, work, spec=spec)
    out = dict(
        binding_id=bid,
        repos=binding["repos"],
        commits=binding["commits"],
        baselines=binding["baselines"],
        scope=binding["scope"],
        level=target_doc["level"],
        required=req,
    )
    if include_progress:
        ev = evaluate_review(
            target_doc, work=work, spec=spec,
            target_snapshot=dict(binding, level=target_doc["level"]),
            required_override=req,
        )
        out.update(
            passed=ev["passed"],
            remaining=ev["remaining"],
            blocked=ev["blocked"],
            ready=ev["ready"],
        )
    return out


def _is_legacy_review(cr):
    return (isinstance(cr, dict) and "verdict" in cr
            and not ({"reviews", "binding_id", "level", "legacy_blocked"} & set(cr)))


def _same_snapshot_fields(cr, target):
    if not isinstance(cr, dict) or not isinstance(target, dict):
        return False
    return (cr.get("repos") == sorted(target["repos"])
            and cr.get("commits") == target["commits"]
            and cr.get("baselines") == target["baselines"]
            and cr.get("scope") == target["scope"])


def _validate_v2_record(cr, work_name, doc, *, allow_required=False):
    """校验新格式审查记录的完整性。返回 (valid_structure, matches_current_reset)。"""
    if not isinstance(cr, dict):
        return False, False
    allowed_keys = V2_FROZEN_REVIEW_KEYS if allow_required else V2_REVIEW_KEYS
    if not set(cr) <= allowed_keys or "verdict" in cr:
        return False, False
    repos = cr.get("repos")
    if not isinstance(repos, list) or not repos or not all(isinstance(r, str) and r for r in repos):
        return False, False
    if repos != sorted(set(repos)):
        return False, False
    for key in ("commits", "baselines", "scope"):
        mapping = cr.get(key)
        if (not isinstance(mapping, dict) or sorted(mapping) != repos
                or not all(isinstance(v, str) and v for v in mapping.values())):
            return False, False
    lvl = cr.get("level")
    if lvl not in LEVELS:
        return False, False
    acc_dig = cr.get("acceptance_digest")
    if not isinstance(acc_dig, str) or not REVIEWER_ID_RE.fullmatch(acc_dig):
        return False, False
    bid = cr.get("binding_id")
    if not isinstance(bid, str) or not REVIEWER_ID_RE.fullmatch(bid):
        return False, False
    legacy_blocked = cr.get("legacy_blocked", False)
    if type(legacy_blocked) is not bool:
        return False, False
    if allow_required and "required" in cr:
        if type(cr["required"]) is not int or cr["required"] < 1:
            return False, False
    reviews = cr.get("reviews")
    if not isinstance(reviews, list):
        return False, False
    seen = {}
    for item in reviews:
        if not isinstance(item, dict) or not set(item) <= {"reviewer_id", "verdict", "resolves"}:
            return False, False
        rid = item.get("reviewer_id")
        verdict = item.get("verdict")
        if (not isinstance(rid, str) or not REVIEWER_ID_RE.fullmatch(rid)
                or rid == LEGACY_BLOCKED_REF or verdict not in ("pass", "blocked")):
            return False, False
        if rid in seen:
            return False, False
        seen[rid] = item
    seen_resolves = set()
    for item in reviews:
        if "resolves" in item:
            target = item["resolves"]
            if (item["verdict"] != "pass" or not isinstance(target, str)
                    or target == item["reviewer_id"] or target in seen_resolves):
                return False, False
            if target == LEGACY_BLOCKED_REF:
                if not legacy_blocked:
                    return False, False
            else:
                if target not in seen or seen[target]["verdict"] != "blocked":
                    return False, False
            seen_resolves.add(target)
    cur_reset = int(doc.get("candidate_reset") or 0)
    expected_cur = review_binding_id(work_name, doc, cr, level=lvl, candidate_reset=cur_reset, acceptance_digest=acc_dig)
    if bid == expected_cur:
        return True, True
    for older in range(cur_reset):
        if bid == review_binding_id(work_name, doc, cr, level=lvl, candidate_reset=older, acceptance_digest=acc_dig):
            return True, False
    return False, False


def review_matches(doc, current=None, *, target_snapshot=None):
    current = doc.get("code_review") if current is None else current
    if not isinstance(current, dict) or not current:
        return False
    if target_snapshot is not None:
        if "commits" in current:
            return _same_snapshot_fields(current, target_snapshot)
        gates = current.get("gates")
        return (isinstance(gates, dict) and set(gates) == set(target_snapshot["repos"])
                and gates == target_snapshot.get("gates"))
    if "commits" in current:
        repos = sorted(doc["repos"])
        if current.get("repos") != repos:
            return False
        present = set(doc.get("commits") or {}) | set(doc.get("gates") or {})
        for field, key in (("commits", "commits"), ("baselines", "baselines"), ("policies", "scope")):
            expected = current.get(key)
            if (not isinstance(expected, dict) or sorted(expected) != repos
                    or not all(isinstance(v, str) and v for v in expected.values())):
                return False
            actual = doc.get(field) or {}
            for alias in present:
                if actual.get(alias) != expected[alias]:
                    return False
        return True
    gates = current.get("gates")
    return isinstance(gates, dict) and set(gates) == set(doc["repos"]) and gates == doc.get("gates")


def evaluate_review(doc, work=None, *, spec=None, current=None, target_snapshot=None,
                    required_override=None, allow_legacy_frozen=False, allow_required_field=False):
    """单一只读审查判定函数：统一返回进度、所属目标版本、就绪状态与缺口码。"""
    effective = view(doc, work) if work is not None else doc
    spec = registry.task_type_for(effective, work) if spec is None else spec
    if required_override is None and not supports_review(spec):
        return dict(enabled=False, required=0, passed=0, remaining=0, blocked=0, ready=True, gap=None, binding_id=None)
    required = required_override if required_override is not None else required_review_rounds(effective, work, spec=spec)
    work_name = _work_name(work)
    expected_level = target_snapshot["level"] if target_snapshot and "level" in target_snapshot else effective.get("level")
    expected_acc = review_scope_digest(effective)
    target_bid = None
    try:
        base_snap = target_snapshot if (target_snapshot and "commits" in target_snapshot) else review_binding(effective, None)
        target_bid = review_binding_id(work_name, effective, base_snap, level=expected_level, acceptance_digest=expected_acc)
    except Error:
        target_bid = None

    cr = effective.get("code_review") if current is None else current
    if cr is None:
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    if not isinstance(cr, dict) or not cr:
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="invalid_code_review", binding_id=target_bid)
    if _is_legacy_review(cr):
        verdict = cr.get("verdict")
        if verdict not in ("pass", "blocked"):
            return dict(enabled=True, required=required, passed=0, remaining=required,
                        blocked=0, ready=False, gap="invalid_code_review", binding_id=target_bid)
        if not review_matches(effective, cr, target_snapshot=target_snapshot):
            return dict(enabled=True, required=required, passed=0, remaining=required,
                        blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
        if verdict == "blocked":
            return dict(enabled=True, required=required, passed=0, remaining=required,
                        blocked=1, ready=False, gap="blocked_code_review", binding_id=target_bid)
        if allow_legacy_frozen:
            return dict(enabled=True, required=required, passed=required, remaining=0,
                        blocked=0, ready=True, gap=None, binding_id=target_bid, historical=True)
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    valid_struct, matches_reset = _validate_v2_record(
        cr, work_name, effective, allow_required=allow_required_field,
    )
    if not valid_struct:
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="invalid_code_review", binding_id=target_bid)
    if not matches_reset or cr["level"] != expected_level or cr["acceptance_digest"] != expected_acc:
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    matched = review_matches(effective, cr, target_snapshot=target_snapshot)
    reviews = cr["reviews"]
    active_resolvers = {item["resolves"] for item in reviews if item["verdict"] == "pass" and item.get("resolves")}
    blocked = sum(1 for item in reviews if item["verdict"] == "blocked" and item["reviewer_id"] not in active_resolvers)
    if cr.get("legacy_blocked") and LEGACY_BLOCKED_REF not in active_resolvers:
        blocked += 1
    passed = sum(1 for item in reviews if item["verdict"] == "pass")
    remaining = max(required - passed, 0)
    if not matched:
        prior_bindings = effective.get("_prior_review_bindings") or ()
        superseded_commits = effective.get("_superseded_commits") or ()
        stored_superseded = (
            target_snapshot is None
            and (
                (target_bid and target_bid in prior_bindings)
                or (effective.get("commits") and commits_digest(effective["commits"]) in superseded_commits)
            )
        )
        cr_superseded = (
            cr["binding_id"] in prior_bindings
            or commits_digest(cr["commits"]) in superseded_commits
        )
        if stored_superseded and not cr_superseded and blocked > 0:
            return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                        blocked=blocked, ready=False, gap="blocked_code_review", binding_id=cr["binding_id"])
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    if blocked > 0:
        return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                    blocked=blocked, ready=False, gap="blocked_code_review", binding_id=cr["binding_id"])
    if passed < required:
        return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=cr["binding_id"])
    return dict(enabled=True, required=required, passed=passed, remaining=0,
                blocked=0, ready=True, gap=None, binding_id=cr["binding_id"])


def review_progress(evaluation):
    out = {k: evaluation[k] for k in ("required", "passed", "remaining", "blocked", "ready")}
    if evaluation.get("binding_id"):
        out["binding_id"] = evaluation["binding_id"]
    if evaluation.get("historical"):
        out["historical"] = True
    return out


def review_error_message(evaluation):
    gap = evaluation.get("gap")
    if gap == "invalid_code_review":
        return "代码审查记录损坏或存在异常字段，禁止放行，请检查后重新审查。"
    if gap == "blocked_code_review":
        return f"存在 {evaluation['blocked']} 项未解决的代码审查阻塞，请修复后重审或由新的独立审查者显式复核。"
    return (f"代码审查未满足要求：已通过 {evaluation['passed']}/{evaluation['required']} 轮，"
            f"还需 {evaluation['remaining']} 位新的独立审查者。")


def review(doc, verdict, snapshot=None, work=None, *, reviewer_id=None, review_of=None,
           resolve_review=None, decision=None):
    """统一的代码审查写入入口：绑定规范快照、去重、支持阻塞收紧与同版误报显式复核。"""
    if verdict is None:
        return
    spec = registry.task_type_for(doc, work)
    require(supports_review(spec), "当前任务类型未启用代码审查门禁。", "INCOMPLETE")
    require(verdict in ("pass", "blocked"), "审查结论仅支持 pass 或 blocked。")
    require(reviewer_id is not None and review_of is not None,
            "登记代码审查结论必须同时提供 --reviewer <审查会话ID> 与 --review-of <binding_id>。")
    validate_reviewer_id(reviewer_id)
    validate_review_of(review_of)
    if resolve_review is not None:
        require(verdict == "pass", "--resolve-review 仅可配合 --review pass 使用。")
        validate_resolve_target(resolve_review)
        require(resolve_review != reviewer_id, "--resolve-review 不能指向当前审查者自身。")
        require(isinstance(decision, str) and bool(decision.strip()),
                "使用 --resolve-review 复核同版阻塞时必须提供 --decision 说明复核理由。")

    binding = review_binding(doc, snapshot)
    work_name = _work_name(work)
    acc_dig = review_scope_digest(doc)
    reactivating = snapshot is not None and _is_snapshot_retired(doc, binding, work_name, acc_dig)
    effective_reset = int(doc.get("candidate_reset") or 0) + (1 if reactivating else 0)
    expected_bid = review_binding_id(work_name, doc, binding, candidate_reset=effective_reset, acceptance_digest=acc_dig)
    if review_of != expected_bid:
        raise Error(
            "CONFLICT",
            "审查目标已变化（代码快照、验收范围或风险等级不一致），请重新获取最新待审目标后再送审。",
            expected_binding_id=expected_bid,
            provided_binding_id=review_of,
        )

    if not reactivating and _is_snapshot_retired(doc, binding, work_name, acc_dig):
        raise Error(
            "CONFLICT",
            "该审查目标对应的代码版本已被更新版本取代，迟到的旧版审查不能覆盖当前审查记录。",
            provided_binding_id=expected_bid,
        )

    existing = doc.get("code_review")
    stored_binding = None
    if snapshot is not None:
        try:
            stored_binding = review_binding(doc, None)
        except Error:
            stored_binding = None
    if reactivating:
        reactivate_if_retired(doc, binding, work=work, stored_binding=stored_binding)
    same_legacy_blocked = (
        not reactivating
        and _is_legacy_review(existing)
        and existing.get("verdict") == "blocked"
        and review_matches(doc, existing, target_snapshot=dict(binding, gates=doc.get("gates")))
    )

    superseded_bid = None
    superseded_existing_commits = None
    if not reactivating and existing is not None and not _is_legacy_review(existing):
        valid_struct, matches_reset = _validate_v2_record(existing, work_name, doc) if isinstance(existing, dict) else (False, False)
        if not valid_struct:
            has_well_formed_diff_snap = (
                isinstance(existing, dict)
                and isinstance(existing.get("repos"), list) and bool(existing.get("repos"))
                and all(isinstance(existing.get(k), dict) and sorted(existing[k]) == sorted(existing["repos"])
                        and all(isinstance(v, str) and v for v in existing[k].values())
                        for k in ("commits", "baselines", "scope"))
                and not _same_snapshot_fields(existing, binding)
            )
            if not has_well_formed_diff_snap:
                raise Error("INVALID_DATA", "当前版本的代码审查记录已损坏，拒绝覆盖，请先修复或更新代码后重审。")
            existing = None
        elif not matches_reset or existing["binding_id"] != expected_bid:
            if matches_reset and not _same_snapshot_fields(existing, binding):
                superseded_bid = existing["binding_id"]
                if existing["commits"] != binding["commits"]:
                    superseded_existing_commits = existing["commits"]
            existing = None
    else:
        existing = None

    if existing is None:
        if superseded_bid:
            record_prior_binding(doc, superseded_bid)
        if superseded_existing_commits is not None:
            mark_superseded_commits(doc, superseded_existing_commits)
        # 若显式 --tree 审查领先于当前已存完整门禁快照（提交、基线或策略有变化），将旧快照标记为已被取代，防止迟到的旧版审查覆盖新阻塞。
        if not reactivating and stored_binding is not None and not _same_snapshot_fields(stored_binding, binding):
            stored_bid = review_binding_id(work_name, doc, stored_binding, acceptance_digest=acc_dig)
            record_prior_binding(doc, stored_bid)
            if stored_binding["commits"] != binding["commits"]:
                mark_superseded_commits(doc, stored_binding["commits"])
        record = dict(
            repos=binding["repos"],
            commits=binding["commits"],
            baselines=binding["baselines"],
            scope=binding["scope"],
            level=doc["level"],
            acceptance_digest=acc_dig,
            binding_id=expected_bid,
            reviews=[],
        )
        if same_legacy_blocked:
            record["legacy_blocked"] = True
    else:
        record = deepcopy(existing)

    reviews = record["reviews"]
    idx = next((i for i, item in enumerate(reviews) if item["reviewer_id"] == reviewer_id), None)
    if idx is not None:
        prev_item = reviews[idx]
        if prev_item["verdict"] == verdict:
            if resolve_review is not None:
                if prev_item.get("resolves") == resolve_review:
                    return
                raise Error("CONFLICT", "已通过的审查者不能重复兼任新复核者，请由新的独立审查者执行 --resolve-review。")
            return
        if prev_item["verdict"] == "pass" and verdict == "blocked":
            reviews[idx] = dict(reviewer_id=reviewer_id, verdict="blocked")
            doc["code_review"] = record
            return
        raise Error("INVALID_STATE",
                    "普通 pass 不能反向覆盖同一审查者的 blocked 结论，请修复后重审或由新的独立审查者使用 --resolve-review 复核。")

    entry = dict(reviewer_id=reviewer_id, verdict=verdict)
    if resolve_review is not None:
        active_resolvers = {item["resolves"] for item in reviews if item["verdict"] == "pass" and item.get("resolves")}
        if resolve_review == LEGACY_BLOCKED_REF:
            require(record.get("legacy_blocked") and LEGACY_BLOCKED_REF not in active_resolvers,
                    "当前版本不存在待复核的旧版阻塞记录。", "INVALID_STATE")
        else:
            target_item = next((item for item in reviews if item["reviewer_id"] == resolve_review), None)
            require(target_item is not None and target_item["verdict"] == "blocked"
                    and resolve_review not in active_resolvers,
                    f"当前版本中不存在待复核的阻塞审查者：{resolve_review}。", "INVALID_STATE")
        entry["resolves"] = resolve_review
    reviews.append(entry)
    doc["code_review"] = record


def review_gap(doc, work=None):
    return evaluate_review(doc, work=work)["gap"]


def plan_required(task, work=None):
    spec = registry.task_type_for(task, work)
    if "confirmed_plan" in spec.complete_guards:
        return True
    if not supports_gate(spec):
        return False
    if task.get("level") != "standard":
        return False
    risks = set(task.get("risk_factors", []))
    return bool(risks & PLAN_RISKS) or not risks


def _coding_delivery_requirements(task, work=None, *, complete_guards=()):
    gset = set(complete_guards)
    items = ["gate"]
    if not gset or "code_review" in gset:
        items.append("code_review")
    if task["level"] == "standard":
        items.append("acceptance")
    if "confirmed_plan" in gset or plan_required(task, work):
        items.append("confirmed_plan")
    if task["level"] == "standard" or task["cases"] or "checklist_pass" in gset or "metric_pass" in gset:
        items.extend(["case", "verify", "review_digest"])
    elif "human_signoff" in gset:
        items.append("review_digest")
    if len(task["repos"]) > 1 and task["status"] != "done":
        items.append("cross_repo_case")
    if "production_observation" in task["risk_factors"]:
        if task["status"] != "done":
            items.append("deployment")
        items.append("production_window")
    if "artifact_digest" in gset:
        items.append("artifact_digest")
    if "conclusion" in gset:
        items.append("conclusion")
    return items


def _coding_delivery_reasons(task, work=None):
    risks = sorted(task.get("risk_factors", []))
    if task["level"] == "light":
        return ["单仓低风险交付，默认保留门禁与代码审查，免正式方案。"]
    if risks == ["cross_repo"]:
        return ["普通跨仓交付，保留每仓门禁、审查、兼容性验证与签收，仅 cross_repo 不强制方案。"]
    if risks:
        return ["命中高风险因素（" + "、".join(risks) + "），执行标准交付与方案校验。"]
    return ["人工指定标准交付，按严格规则要求已确认方案与独立签收。"]


def _coding_replay_requirements(task, work=None, *, complete_guards=()):
    gset = set(complete_guards)
    items = ["candidate", "case", "verify"]
    if "confirmed_plan" in gset:
        items.append("confirmed_plan")
    if "artifact_digest" in gset:
        items.append("artifact_digest")
    if "human_signoff" in gset:
        items.append("review_digest")
    if "conclusion" in gset:
        items.append("conclusion")
    return items


def _coding_replay_reasons(task, work=None):
    return ["离线回测任务须校验同一批次固定样本。"]


def _coding_conclusion_requirements(task, work=None):
    return ["conclusion"]


def _coding_conclusion_reasons(task, work=None):
    return ["审查与调查任务按结论和阻塞收尾。"]


def policy_provider(name, complete_guards, create_prepare):
    gset = set(complete_guards)
    has_risk = "classify_coding_risk" in create_prepare
    has_gate = "git_gate" in gset
    has_replay = has_risk and "metric_pass" in gset and not has_gate
    if has_gate:
        return (
            lambda task, work=None: _coding_delivery_requirements(task, work, complete_guards=complete_guards),
            _coding_delivery_reasons,
        )
    if has_replay:
        return (
            lambda task, work=None: _coding_replay_requirements(task, work, complete_guards=complete_guards),
            _coding_replay_reasons,
        )
    if has_risk and gset <= {"no_blocker", "conclusion"} and "conclusion" in gset:
        return (_coding_conclusion_requirements, _coding_conclusion_reasons)
    return None
