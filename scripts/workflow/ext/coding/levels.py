"""Coding 领域风险分级与代码审查规则（作为 ext/coding 扩展挂接进微内核）。"""
from copy import deepcopy
from fnmatch import fnmatchcase
import re

from ... import registry
from ...core import Error, digest, require, text

LEVELS = ("light", "standard")
DEFAULT_MAX_REWORK_ROUNDS = {"light": 1, "standard": 2}
LARGE_DIFF_FILE_THRESHOLD = 40
WAIVE_REVIEWER_PREFIX = "owner-waive:"
REVIEWER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
V2_REVIEW_KEYS = frozenset((
    "repos", "commits", "baselines", "scope", "level", "acceptance_digest",
    "binding_id", "reviews",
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
    if task["status"] == "observing" or task.get("deployment"):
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
    """校验 code_review 门禁参数：rounds.{light,standard} 为下限且 Work 不得低于 Pack；max_rework_rounds 可选，为自动返工上限。"""
    require(isinstance(cfg, dict), f"{path} 缺失或必须是对象。", "INVALID_DATA")
    extra = sorted(set(cfg) - {"rounds", "max_rework_rounds"})
    require(not extra, f"{path} 包含未知参数：{', '.join(extra)}。", "INVALID_DATA")
    rounds = cfg.get("rounds")
    require(isinstance(rounds, dict), f"{path}.rounds 缺失或必须是对象。", "INVALID_DATA")
    missing = [lvl for lvl in LEVELS if lvl not in rounds]
    require(not missing, f"{path}.rounds 缺少等级配置：{', '.join(missing)}。", "INVALID_DATA")
    extra_lvl = sorted(set(rounds) - set(LEVELS))
    require(not extra_lvl, f"{path}.rounds 包含未知等级：{', '.join(extra_lvl)}。", "INVALID_DATA")
    for lvl in LEVELS:
        val = rounds[lvl]
        min_val = 0 if lvl == "light" else 1
        require(type(val) is int and val >= min_val,
                f"{path}.rounds.{lvl} 必须是不小于 {min_val} 的整数。", "INVALID_DATA")
    if isinstance(base_cfg, dict) and isinstance(base_cfg.get("rounds"), dict):
        base_rounds = base_cfg["rounds"]
        for lvl in LEVELS:
            base_val = base_rounds.get(lvl)
            if type(base_val) is int:
                require(rounds[lvl] >= base_val,
                        f"{path}.rounds.{lvl} 不能从 {base_val} 降到 {rounds[lvl]}。", "INVALID_DATA")
    require(rounds["standard"] >= rounds["light"],
            f"{path}.rounds.standard ({rounds['standard']}) 不得小于 light ({rounds['light']})。", "INVALID_DATA")
    if "max_rework_rounds" in cfg:
        caps = cfg.get("max_rework_rounds")
        require(isinstance(caps, dict) and bool(caps), f"{path}.max_rework_rounds 必须是非空对象。", "INVALID_DATA")
        extra_cap = sorted(set(caps) - set(LEVELS))
        require(not extra_cap, f"{path}.max_rework_rounds 包含未知等级：{', '.join(extra_cap)}。", "INVALID_DATA")
        for lvl, val in caps.items():
            require(type(val) is int and val >= 1,
                    f"{path}.max_rework_rounds.{lvl} 必须是严格正整数（>= 1）。", "INVALID_DATA")


def validate_reviewer_id(reviewer_id, label="--reviewer"):
    require(isinstance(reviewer_id, str) and bool(REVIEWER_ID_RE.fullmatch(reviewer_id)),
            f"{label} 格式无效（仅允许 1-128 位 ASCII 字母、数字和 ._:-）。")
    require(not reviewer_id.startswith(WAIVE_REVIEWER_PREFIX),
            f"{label} 不能使用系统保留前缀 {WAIVE_REVIEWER_PREFIX}。")
    return reviewer_id


def validate_review_of(binding_id):
    require(isinstance(binding_id, str) and bool(REVIEWER_ID_RE.fullmatch(binding_id)),
            "--review-of 必须提供有效的审查目标 binding_id。")
    return binding_id


def validate_resolve_target(target, label="--resolve-review"):
    require(isinstance(target, str) and bool(REVIEWER_ID_RE.fullmatch(target)),
            f"{label} 格式无效。")
    return target


def _waive_reviewer_id(target):
    raw = WAIVE_REVIEWER_PREFIX + target
    if len(raw) <= 128 and REVIEWER_ID_RE.fullmatch(raw):
        return raw
    return WAIVE_REVIEWER_PREFIX + digest(target)[:32]


def _is_closed_loop(work):
    return work is not None and registry.workflow_for(work).autonomy.mode == "closed-loop"


def validate_review_cli_args(args, *, allow_resolve=False, allow_waive=False):
    verdict = getattr(args, "review", None)
    reviewer = getattr(args, "reviewer", None)
    review_of = getattr(args, "review_of", None)
    resolve_review = getattr(args, "resolve_review", None) if allow_resolve else None
    waive_review = getattr(args, "waive_review", None) if allow_waive else None
    if waive_review is not None:
        require(verdict is None, "--waive-review 不能与 --review 同时使用。")
        require(reviewer is None and resolve_review is None,
                "--waive-review 不能与 --reviewer 或 --resolve-review 同时使用。")
        require(review_of is not None,
                "使用 --waive-review 豁免阻塞时必须同时提供 --review-of <binding_id>。")
        validate_resolve_target(waive_review, "--waive-review")
        validate_review_of(review_of)
        decision = getattr(args, "decision", None)
        require(isinstance(decision, str) and bool(decision.strip()),
                "使用 --waive-review 豁免同版误报阻塞时必须提供 --decision 说明经 Owner 确认的放行理由。")
        return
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
    wf = registry.workflow_for(work) if work is not None else None
    spec = registry.task_type_for(task, work) if spec is None else spec
    cfg = spec.guard_config.get("code_review")
    validate_code_review_config(cfg, path=f"task_types.{spec.name}.guard_config.code_review")
    lvl = task.get("level") or "light"
    require(lvl in LEVELS, f"未知任务风险等级：{lvl}。", "INVALID_DATA")
    rounds = cfg["rounds"][lvl]
    if wf is not None and wf.autonomy.mode == "closed-loop":
        return max(rounds, 1)
    return rounds


def max_rework_rounds(task, work=None, *, spec=None):
    spec = registry.task_type_for(task, work) if spec is None else spec
    cfg = spec.guard_config.get("code_review")
    validate_code_review_config(cfg, path=f"task_types.{spec.name}.guard_config.code_review")
    lvl = task.get("level") or "light"
    require(lvl in LEVELS, f"未知任务风险等级：{lvl}。", "INVALID_DATA")
    caps = cfg.get("max_rework_rounds")
    if isinstance(caps, dict) and lvl in caps:
        return caps[lvl]
    return DEFAULT_MAX_REWORK_ROUNDS[lvl]


def _active_resolvers(reviews, work=None):
    resolve_verdicts = ("pass",) if _is_closed_loop(work) else ("pass", "waived")
    return {
        item["resolves"] for item in (reviews or ())
        if item.get("verdict") in resolve_verdicts and item.get("resolves")
    }


def rework_rounds(doc, work=None):
    raw = doc.get("_blocked_review_bindings")
    bindings = list(dict.fromkeys(b for b in (raw or ()) if isinstance(b, str) and b))
    if _is_closed_loop(work):
        cr = doc.get("code_review")
        if isinstance(cr, dict) and isinstance(cr.get("reviews"), list) and isinstance(cr.get("binding_id"), str):
            active_res = _active_resolvers(cr["reviews"], work=work)
            has_unres_block = any(
                item.get("verdict") == "blocked" and item.get("reviewer_id") not in active_res
                for item in cr["reviews"]
            )
            if has_unres_block and cr["binding_id"] not in bindings:
                bindings.append(cr["binding_id"])
    return len(bindings)


def _last_review_was_blocked(doc, work=None):
    cr = doc.get("code_review")
    if not isinstance(cr, dict):
        return False
    if _is_legacy_review(cr):
        return cr.get("verdict") == "blocked"
    reviews = cr.get("reviews")
    if not isinstance(reviews, list):
        return False
    active_res = _active_resolvers(reviews, work=work)
    return any(
        item.get("verdict") == "blocked" and item.get("reviewer_id") not in active_res
        for item in reviews
    )


def rework_limit_warning(doc, work=None, *, spec=None):
    spec = registry.task_type_for(doc, work) if spec is None else spec
    if not supports_review(spec):
        return None
    rr = rework_rounds(doc, work=work)
    mr = max_rework_rounds(doc, work, spec=spec)
    if rr < mr or not _last_review_was_blocked(doc, work=work):
        return None
    return (
        f"本任务代码审查打回已达上限（{rr}/{mr} 轮），禁止继续无人值守返工重审；"
        "请先向用户汇报分歧拍板，或对误报阻塞使用 --resolve-review 走独立复核止损。"
    )


def apply_rework_fuse(doc, work=None, *, spec=None):
    """返回返工上限告警；在 closed-loop 模式下自动写入 blocker 触发硬熔断。"""
    warn = rework_limit_warning(doc, work, spec=spec)
    if not warn or work is None:
        return warn
    wf = registry.workflow_for(work)
    if wf is not None and wf.autonomy.mode == "closed-loop" and not doc.get("blocker"):
        doc["blocker"] = warn
    return warn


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
    """仅对审查覆盖的验收条件求摘要；固定验收用例（cases）与普通进度备注独立守卫，不令代码审查失效。"""
    return digest([
        (doc.get("acceptance") or "").strip(),
    ])


def _legacy_review_scope_digest(doc):
    """兼容历史已落盘（含 cases）的活跃任务审查记录。"""
    return digest([
        (doc.get("acceptance") or "").strip(),
        sorted(doc.get("cases") or ()),
    ])


def _acceptance_digest_matches(doc, recorded_digest, expected_digest):
    return recorded_digest == expected_digest or recorded_digest == _legacy_review_scope_digest(doc)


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


def _record_last_reviewed_commits(doc, commits):
    if isinstance(commits, dict) and commits:
        doc["_last_reviewed_commits"] = {r: commits[r] for r in sorted(commits)}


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
    if isinstance(snapshot, dict) and isinstance(snapshot.get("ancestor_prev_commits"), dict):
        prev_commits = {}
        incremental_ranges = {}
        for alias in binding["repos"]:
            prev_sha = snapshot["ancestor_prev_commits"].get(alias)
            cur_sha = binding["commits"][alias]
            if isinstance(prev_sha, str) and prev_sha and prev_sha != cur_sha:
                prev_commits[alias] = prev_sha
                incremental_ranges[alias] = f"{prev_sha}..{cur_sha}"
        if prev_commits:
            out["prev_commits"] = prev_commits
            out["incremental_ranges"] = incremental_ranges
            out["review_scope_hint"] = (
                "已验证上次审查提交为当前 HEAD 的祖先，incremental_ranges 可作为返工定位导航；"
                "审查时仍须结合相关调用链与既有未解决阻塞项核查完整正确性。"
            )
    if include_progress:
        ev = evaluate_review(
            target_doc, work=work, spec=spec,
            target_snapshot=dict(binding, level=target_doc["level"]),
            required_override=req,
        )
        rr = rework_rounds(target_doc, work=work)
        mr = max_rework_rounds(target_doc, work, spec=spec)
        out.update(
            passed=ev["passed"],
            remaining=ev["remaining"],
            blocked=ev["blocked"],
            ready=ev["ready"],
            rework_rounds=rr,
            max_rework_rounds=mr,
            rework_limit_reached=rr >= mr,
        )
        if ev.get("waived"):
            out["waived"] = ev["waived"]
    return out


def _is_legacy_review(cr):
    return (isinstance(cr, dict) and "verdict" in cr
            and not ({"reviews", "binding_id", "level"} & set(cr)))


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
                or verdict not in ("pass", "blocked", "waived")):
            return False, False
        if rid in seen:
            return False, False
        seen[rid] = item
    seen_resolves = set()
    for item in reviews:
        if item["verdict"] == "waived" and "resolves" not in item:
            return False, False
        if "resolves" in item:
            target = item["resolves"]
            key = (item["verdict"], target)
            if (item["verdict"] not in ("pass", "waived") or not isinstance(target, str)
                    or target == item["reviewer_id"] or key in seen_resolves):
                return False, False
            if target not in seen or seen[target]["verdict"] != "blocked":
                return False, False
            seen_resolves.add(key)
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
        if required == 0:
            return dict(enabled=True, required=0, passed=0, remaining=0,
                        blocked=0, ready=True, gap=None, binding_id=target_bid)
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
            if required == 0:
                return dict(enabled=True, required=0, passed=0, remaining=0,
                            blocked=0, ready=True, gap=None, binding_id=target_bid)
            return dict(enabled=True, required=required, passed=0, remaining=required,
                        blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
        if verdict == "blocked":
            return dict(enabled=True, required=required, passed=0, remaining=required,
                        blocked=1, ready=False, gap="blocked_code_review", binding_id=target_bid)
        if allow_legacy_frozen or required == 0:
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
    matched = review_matches(effective, cr, target_snapshot=target_snapshot)
    reviews = cr["reviews"]
    closed_loop = _is_closed_loop(work)
    active_resolvers = _active_resolvers(reviews, work=work)
    blocked = sum(1 for item in reviews if item["verdict"] == "blocked" and item["reviewer_id"] not in active_resolvers)
    passed = sum(1 for item in reviews if item["verdict"] == "pass")
    waived = 0 if closed_loop else sum(1 for item in reviews if item["verdict"] == "waived")
    effective_passed = passed + waived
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
    if not matches_reset or cr["level"] != expected_level or not _acceptance_digest_matches(effective, cr["acceptance_digest"], expected_acc):
        if required == 0:
            if blocked > 0 and (matched or (stored_superseded and not cr_superseded)):
                return dict(enabled=True, required=0, passed=passed, remaining=0,
                            blocked=blocked, ready=False, gap="blocked_code_review", binding_id=cr["binding_id"])
            return dict(enabled=True, required=0, passed=0, remaining=0,
                        blocked=0, ready=True, gap=None, binding_id=target_bid)
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    remaining = max(required - effective_passed, 0)
    if not matched:
        if stored_superseded and not cr_superseded and blocked > 0:
            return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                        blocked=blocked, ready=False, gap="blocked_code_review", binding_id=cr["binding_id"])
        if required == 0:
            return dict(enabled=True, required=0, passed=0, remaining=0,
                        blocked=0, ready=True, gap=None, binding_id=target_bid)
        return dict(enabled=True, required=required, passed=0, remaining=required,
                    blocked=0, ready=False, gap="missing_code_review", binding_id=target_bid)
    if blocked > 0:
        return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                    blocked=blocked, waived=waived, ready=False, gap="blocked_code_review", binding_id=cr["binding_id"])
    if effective_passed < required:
        return dict(enabled=True, required=required, passed=passed, remaining=remaining,
                    blocked=0, waived=waived, ready=False, gap="missing_code_review", binding_id=cr["binding_id"])
    return dict(enabled=True, required=required, passed=passed, remaining=0,
                blocked=0, waived=waived, ready=True, gap=None, binding_id=cr["binding_id"])


def review_progress(evaluation):
    out = {k: evaluation[k] for k in ("required", "passed", "remaining", "blocked", "ready")}
    if evaluation.get("binding_id"):
        out["binding_id"] = evaluation["binding_id"]
    if evaluation.get("waived"):
        out["waived"] = evaluation["waived"]
    if evaluation.get("historical"):
        out["historical"] = True
    return out


def review_error_message(evaluation):
    gap = evaluation.get("gap")
    if gap == "invalid_code_review":
        return "代码审查记录损坏或存在异常字段，禁止放行，请检查后重新审查。"
    if gap == "blocked_code_review":
        return (f"存在 {evaluation['blocked']} 项未解决的代码审查阻塞，请修复后重审，"
                "或由新的独立审查者使用 --resolve-review 复核（supervised 模式经 Owner 确认亦可使用 --waive-review 显式豁免）。")
    waived = evaluation.get("waived") or 0
    if waived > 0:
        return (f"代码审查未满足要求：已独立通过 {evaluation['passed']} 轮、显式豁免 {waived} 轮"
                f"（要求 {evaluation['required']} 轮），还需 {evaluation['remaining']} 位新的独立审查者。")
    return (f"代码审查未满足要求：已通过 {evaluation['passed']}/{evaluation['required']} 轮，"
            f"还需 {evaluation['remaining']} 位新的独立审查者。")


def _record_blocked_binding(doc, bid):
    if not isinstance(bid, str) or not bid:
        return
    blocked = list(doc.get("_blocked_review_bindings") or ())
    if bid not in blocked:
        blocked.append(bid)
        doc["_blocked_review_bindings"] = blocked[-32:]


def _clear_blocked_binding_if_resolved(doc, record, work=None):
    reviews = record.get("reviews") or ()
    active_resolvers = _active_resolvers(reviews, work=work)
    still_blocked = any(
        item["verdict"] == "blocked" and item["reviewer_id"] not in active_resolvers
        for item in reviews
    )
    if still_blocked:
        return
    bid = record.get("binding_id")
    blocked = doc.get("_blocked_review_bindings")
    if isinstance(blocked, list) and bid in blocked:
        remaining = [b for b in blocked if b != bid]
        if remaining:
            doc["_blocked_review_bindings"] = remaining
        else:
            doc.pop("_blocked_review_bindings", None)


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
            legacy_same_review = (
                matches_reset
                and existing["level"] == doc["level"]
                and _same_snapshot_fields(existing, binding)
                and _acceptance_digest_matches(doc, existing["acceptance_digest"], acc_dig)
            )
            if legacy_same_review:
                old_bid = existing["binding_id"]
                existing = deepcopy(existing)
                existing["acceptance_digest"] = acc_dig
                existing["binding_id"] = expected_bid
                blocked_list = doc.get("_blocked_review_bindings")
                if isinstance(blocked_list, list) and old_bid in blocked_list:
                    doc["_blocked_review_bindings"] = list(dict.fromkeys(
                        expected_bid if b == old_bid else b for b in blocked_list
                    ))
            else:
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
            _record_blocked_binding(doc, record["binding_id"])
            _record_last_reviewed_commits(doc, binding["commits"])
            return
        raise Error("INVALID_STATE",
                    "普通 pass 不能反向覆盖同一审查者的 blocked 结论，请修复后重审或由新的独立审查者使用 --resolve-review 复核。")

    entry = dict(reviewer_id=reviewer_id, verdict=verdict)
    if resolve_review is not None:
        active_resolvers = _active_resolvers(reviews, work=work)
        target_item = next((item for item in reviews if item["reviewer_id"] == resolve_review), None)
        require(target_item is not None and target_item["verdict"] == "blocked"
                and resolve_review not in active_resolvers,
                f"当前版本中不存在待复核的阻塞审查者：{resolve_review}。", "INVALID_STATE")
        entry["resolves"] = resolve_review
    reviews.append(entry)
    doc["code_review"] = record
    _record_last_reviewed_commits(doc, binding["commits"])
    if verdict == "blocked":
        _record_blocked_binding(doc, record["binding_id"])
    elif resolve_review is not None:
        _clear_blocked_binding_if_resolved(doc, record, work=work)


def waive_review(doc, target_reviewer, snapshot=None, work=None, *, review_of=None, decision=None):
    """仅 supervised 模式：经 Owner 明确确认后显式豁免同版本误报阻塞（记为 waived，不冒充独立 pass）。"""
    if target_reviewer is None:
        return
    spec = registry.task_type_for(doc, work)
    require(supports_review(spec), "当前任务类型未启用代码审查门禁。", "INCOMPLETE")
    if _is_closed_loop(work):
        raise Error(
            "INVALID_STATE",
            "closed-loop 自治模式禁止使用 --waive-review 自行豁免代码审查阻塞。",
            details={"reason": "CLOSED_LOOP_WAIVE_FORBIDDEN"},
        )
    validate_resolve_target(target_reviewer, "--waive-review")
    validate_review_of(review_of)
    require(isinstance(decision, str) and bool(decision.strip()),
            "使用 --waive-review 豁免同版误报阻塞时必须提供 --decision 说明经 Owner 确认的放行理由。")

    binding = review_binding(doc, snapshot)
    work_name = _work_name(work)
    acc_dig = review_scope_digest(doc)
    expected_bid = review_binding_id(work_name, doc, binding, acceptance_digest=acc_dig)
    if review_of != expected_bid:
        raise Error(
            "CONFLICT",
            "审查目标已变化（代码快照、验收范围或风险等级不一致），请重新获取最新待审目标后再豁免。",
            expected_binding_id=expected_bid,
            provided_binding_id=review_of,
        )
    existing = doc.get("code_review")
    if not isinstance(existing, dict) or _is_legacy_review(existing):
        raise Error("INVALID_STATE", "当前版本不存在可豁免的阻塞审查记录。")
    valid_struct, matches_reset = _validate_v2_record(existing, work_name, doc)
    if not valid_struct or not matches_reset or existing.get("binding_id") != expected_bid:
        raise Error("INVALID_STATE", "当前版本的阻塞审查记录与目标快照不匹配，无法豁免。")

    record = deepcopy(existing)
    reviews = record["reviews"]
    active_resolvers = _active_resolvers(reviews, work=work)
    target_item = next((item for item in reviews if item["reviewer_id"] == target_reviewer), None)
    require(target_item is not None and target_item["verdict"] == "blocked"
            and target_reviewer not in active_resolvers,
            f"当前版本中不存在待豁免的阻塞审查者：{target_reviewer}。", "INVALID_STATE")
    waiver_id = _waive_reviewer_id(target_reviewer)
    existing_waiver = next((item for item in reviews if item["reviewer_id"] == waiver_id), None)
    if existing_waiver is not None:
        if existing_waiver.get("verdict") == "waived" and existing_waiver.get("resolves") == target_reviewer:
            return
        raise Error("CONFLICT", f"豁免标识 {waiver_id} 已被其他审查记录占用，无法写入豁免。")
    reviews.append(dict(reviewer_id=waiver_id, verdict="waived", resolves=target_reviewer))
    doc["code_review"] = record
    _clear_blocked_binding_if_resolved(doc, record, work=work)
    _record_last_reviewed_commits(doc, binding["commits"])


def review_gap(doc, work=None):
    return evaluate_review(doc, work=work)["gap"]


def plan_required(task, work=None):
    spec = registry.task_type_for(task, work)
    if "confirmed_plan" in spec.complete_guards:
        return True
    if not supports_gate(spec):
        return False
    if work is not None and registry.workflow_for(work).autonomy.mode == "closed-loop":
        return False
    if task.get("level") != "standard":
        return False
    risks = set(task.get("risk_factors", []))
    return bool(risks & PLAN_RISKS) or not risks


def _coding_delivery_requirements(task, work=None, *, complete_guards=()):
    gset = set(complete_guards)
    is_closed_loop = work is not None and registry.workflow_for(work).autonomy.mode == "closed-loop"
    items = ["gate"]
    if not gset or "code_review" in gset:
        req_rounds = required_review_rounds(task, work) if work is not None else (0 if task.get("level") == "light" else 1)
        if req_rounds > 0 or task.get("code_review") is not None:
            items.append("code_review")
    if task["level"] == "standard":
        items.append("acceptance")
    if "confirmed_plan" in gset or plan_required(task, work):
        items.append("confirmed_plan")
    if (task["level"] == "standard" and not is_closed_loop) or task["cases"] or "checklist_pass" in gset or "metric_pass" in gset:
        items.extend(["case", "verify"])
    if "human_signoff" in gset:
        items.append("review_digest")
    if len(task["repos"]) > 1 and task["status"] != "done" and not is_closed_loop:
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
        return ["单仓低风险交付（L1 轻量通道）：保留门禁与作者自检，默认免正式方案与独立盲审。"]
    if risks == ["cross_repo"]:
        return ["普通跨仓交付，保留每仓门禁、独立审查与兼容性验证，仅 cross_repo 不强制方案。"]
    if risks:
        return ["命中高风险因素（" + "、".join(risks) + "），执行标准交付、方案校验与独立审查。"]
    return ["人工指定标准交付，按严格规则要求已确认方案与独立审查。"]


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
