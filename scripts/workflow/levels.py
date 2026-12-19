"""任务的工作量由交付风险决定。自动识别的风险只追加，不随一次缩小的 diff 消失。"""
from fnmatch import fnmatchcase

from .core import require, text

LEVELS = ("light", "standard")
RISKS = ("cross_repo", "database", "public_api", "auth", "critical_business",
         "performance", "reliability", "replay", "rollout", "production_observation", "explicit")
PLAN_RISKS = frozenset(RISKS) - {"cross_repo", "replay"}
DEFAULT_PATHS = {
    "database": ["*db/migration/*", "*db/v2Migration/*", "*migrations/*", "*.sql"],
    "public_api": ["*.proto", "*openapi*.yaml", "*openapi*.json", "*openapi*.yml"],
    "auth": ["*/auth/*", "*/security/*", "*Authorization*", "*Authentication*"],
    "reliability": ["*CircuitBreaker*", "*circuit-breaker*"],
}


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


def factors(task):
    risks = set(task.get("risk_factors", []))
    if len(task["repos"]) > 1:
        risks.add("cross_repo")
    if task["type"] == "replay":
        risks.add("replay")
    if task["env"] == "prod" or task["status"] == "observing":
        risks.add("production_observation")
    return risks


def classify(doc, requested=None, risks=(), reason=None):
    previous = doc.get("level")
    factors_now = factors(doc).union(risks)
    if requested == "light" and previous == "standard":
        require(not factors_now, "仍有高风险因素，不能降级。", "INVALID_STATE",
                risk_factors=sorted(factors_now))
        doc["decisions"].append("降级依据：" + text(reason, 1024))
    require(not reason or (requested == "light" and previous == "standard"), "仅人工降级时需要 --reason。")
    doc["level"] = "standard" if factors_now else (requested or previous or "light")
    doc["risk_factors"] = sorted(factors_now)
    if previous and previous != doc["level"]:
        # 等级影响签收要求，不改变本次测试事实，也不能解除已有阻塞。
        doc["scope_rev"] = doc.get("scope_rev", 0) + 1
        doc.pop("code_review", None)


def view(doc):
    """历史任务按已有事实展示等级，不重写已结束任务。"""
    if doc["kind"] == "task" and ("level" not in doc or factors(doc) != set(doc.get("risk_factors", []))):
        doc = dict(doc)
        classify(doc, doc.get("level") or ("standard" if doc["type"] == "delivery" else None))
    return doc


def review_binding(doc, snapshot=None):
    repos = sorted(doc["repos"])
    if snapshot is not None:
        require(sorted(snapshot["commits"]) == repos and sorted(snapshot["baselines"]) == repos
                and sorted(snapshot["scope"]) == repos, "审查范围必须覆盖任务的全部仓库。")
        return dict(repos=repos, commits=dict(snapshot["commits"]),
                    baselines=dict(snapshot["baselines"]), scope=dict(snapshot["scope"]))
    commits = doc.get("commits") or {}
    baselines = doc.get("baselines") or {}
    policies = doc.get("policies") or {}
    if set(commits) == set(repos) and set(baselines) == set(repos) and set(policies) == set(repos):
        return dict(repos=repos, commits={r: commits[r] for r in repos},
                    baselines={r: baselines[r] for r in repos}, scope={r: policies[r] for r in repos})
    require(set(doc.get("gates", {})) == set(repos), "请先完成各仓门禁，或通过 --tree 指定已提交的工作树进行审查。", "INCOMPLETE")
    return dict(gates=dict(doc["gates"]))


def review(doc, verdict, snapshot=None):
    if verdict is not None:
        require(doc["type"] == "delivery", "只有交付任务记录代码审查结论。", "INCOMPLETE")
        binding = review_binding(doc, snapshot)
        doc["code_review"] = dict(verdict=verdict, **binding)


def review_matches(doc, current=None):
    current = doc.get("code_review") if current is None else current
    if not isinstance(current, dict) or not current:
        return False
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


def review_gap(doc):
    current = doc.get("code_review") or {}
    if not current or not review_matches(doc, current):
        return "missing_code_review"
    if current.get("verdict") != "pass":
        return "blocked_code_review"


def plan_required(task):
    if task["type"] != "delivery" or task["level"] != "standard":
        return False
    risks = set(task.get("risk_factors", []))
    return bool(risks & PLAN_RISKS) or not risks


def requirements(task):
    if task["type"] in ("review", "investigation"):
        return ["conclusion"]
    if task["type"] == "replay":
        return ["candidate", "case", "verify"]
    items = ["gate", "code_review"]
    if task["level"] == "standard":
        items.append("acceptance")
    if plan_required(task):
        items.append("confirmed_plan")
    if task["level"] == "standard" or task["cases"]:
        items.extend(["case", "verify", "review_digest"])
    if len(task["repos"]) > 1 and task["status"] != "done":
        items.append("cross_repo_case")
    if "production_observation" in task["risk_factors"]:
        if task["status"] != "done":
            items.append("deployment")
        items.append("production_window")
    return items


def reasons(task):
    risks = sorted(task.get("risk_factors", []))
    notes = []
    if task["type"] in ("review", "investigation"):
        notes.append("审查与调查任务按结论和阻塞收尾。")
    elif task["type"] == "replay":
        notes.append("离线回测任务须校验同一批次固定样本。")
    elif task["level"] == "light":
        notes.append("单仓低风险交付，默认保留门禁与代码审查，免正式方案。")
    elif risks == ["cross_repo"]:
        notes.append("普通跨仓交付，保留每仓门禁、审查、兼容性验证与签收，仅 cross_repo 不强制方案。")
    elif risks:
        notes.append("命中高风险因素（" + "、".join(risks) + "），执行标准交付与方案校验。")
    else:
        notes.append("人工指定标准交付，按严格规则要求已确认方案与独立签收。")
    return dict(level=task["level"], risk_factors=risks, plan_required=plan_required(task), summary=notes)

