"""对比例和单项功能检查作出判定。只接受结构化摘要，拒绝自报批准。"""
import json
import re
from datetime import datetime, timezone
from decimal import Decimal

from . import levels
from .core import Error, fields, require, text, read, digest, now, safe

RUNNER = "error-rate-v1"
CHECKLIST = "checklist-v1"
RUNNERS = (RUNNER, CHECKLIST)
ENVIRONMENTS = ("local", "test", "dev", "sat", "prod")


def label(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value),
            "版本、快照或配置标识无效。")
    return value


def rules(data):
    if isinstance(data, dict) and data.get("runner") == CHECKLIST:
        fields(data, ("runner",))
        return {"runner": CHECKLIST}
    if isinstance(data, dict) and data.get("runner") == RUNNER:
        data = {key: value for key, value in data.items() if key != "runner"}
    fields(data, ("metric", "min_samples", "max_rate", "max_errors", "hours", "snapshot", "require_peak"))
    require(type(data.get("min_samples")) is int and data["min_samples"] > 0,
            "min_samples 必须是正整数。")
    require(("max_errors" in data) != ("max_rate" in data), "max_rate 和 max_errors 必须二选一。")
    if "max_errors" in data:
        require(type(data["max_errors"]) is int and data["max_errors"] >= 0, "max_errors 须为非负整数。")
    else:
        require(type(data.get("max_rate")) in (int, float) and 0 < data["max_rate"] <= 1,
                "max_rate 是大于 0 且不超过 1 的严格上界。")
    require(type(data.get("hours", 0)) is int and 0 <= data.get("hours", 0) <= 8760,
            "hours 必须是有效整数。")
    require(type(data.get("require_peak", False)) is bool, "require_peak 须为布尔值。")
    normalized = dict(data, metric=label(data.get("metric")), snapshot=label(data.get("snapshot")),
                      hours=data.get("hours", 0))
    if not normalized.get("require_peak"):
        normalized.pop("require_peak", None)
    return normalized


def moment(value):
    try:
        t = datetime.fromisoformat(text(value, 40).replace("Z", "+00:00"))
    except ValueError:
        t = None
    require(t and t.utcoffset() is not None, "时间必须使用带时区的 ISO 8601 格式。")
    return t


def measure(rule, sample):
    if rule.get("runner") == CHECKLIST:
        fields(sample, ("status",))
        state = sample.get("status", "not_run")
        states = {"pass": "pass", "fail": "fail", "blocked": "error", "not_run": "unknown"}
        require(isinstance(state, str) and state in states, "功能检查需要 pass、fail、blocked 或 not_run。")
        return dict(sample=sample, rule=rule, status=states[state],
                    gaps=[state] if state in ("blocked", "not_run") else [])
    fields(sample, ("total", "errors", "coverage", "peak_coverage", "snapshot", "from", "to", "deployed", "failed"))
    if "snapshot" in sample:
        label(sample["snapshot"])
    for k in ("from", "to", "deployed"):
        if k in sample:
            moment(sample[k])
    for k in ("coverage", "peak_coverage", "failed"):
        require(type(sample.get(k, False)) is bool, "覆盖率和执行失败标志须为布尔值。")
    for k in ("total", "errors"):
        require(k not in sample or type(sample[k]) is int and 0 <= sample[k] < 2**63,
                "样本量和失败量须为非负整数。")
    n, e = sample.get("total"), sample.get("errors")
    gaps = []
    if n is None or e is None or n < rule["min_samples"] or e > n:
        gaps.append("insufficient_counts")
    if sample.get("snapshot") != rule["snapshot"]:
        gaps.append("snapshot_mismatch")
    if sample.get("coverage") is not True:
        gaps.append("incomplete_coverage")
    if rule.get("require_peak") and sample.get("peak_coverage") is not True:
        gaps.append("incomplete_peak_coverage")
    if rule["hours"]:
        if not all(k in sample for k in ("deployed", "from", "to")):
            gaps.append("missing_window")
        else:
            deployed, start, end = (moment(sample[k]) for k in ("deployed", "from", "to"))
            if (start != deployed or end > datetime.now(timezone.utc) or
                    (end - start).total_seconds() < rule["hours"] * 3600):
                gaps.append("incomplete_window")
    result = dict(sample=sample, rule=rule, gaps=gaps)
    if sample.get("failed"):
        return dict(result, status="error")
    if gaps:
        return dict(result, status="unknown")
    if "max_errors" in rule:
        passed = e <= rule["max_errors"]
    else:
        passed = Decimal(e) < Decimal(n) * Decimal(str(rule["max_rate"]))
    return dict(result, rate=e / n, status="pass" if passed else "fail")


def pinned(store, ref, kind="case"):
    name, _, number = ref.partition("@")
    require(re.fullmatch(r"[1-9][0-9]{0,5}", number),
            "请固定版本，例如 CASE-…@1。")
    doc = store.get(name, kind)
    require(int(number) <= len(doc.get("versions", [])), "未发布该版本。", "NOT_FOUND")
    return doc["versions"][int(number) - 1]


def runner_for(definitions):
    names = {rule.get("runner", RUNNER) for rule in definitions.values()}
    return "mixed" if len(names) > 1 else next(iter(names), RUNNER)


def fixture_sample(version, ref, rule):
    # 功能检查以用例版本为键，避免不同用例共享同一份结果。
    return version.get(ref if rule.get("runner") == CHECKLIST else rule["metric"], {})


def period(window):
    """同一时刻的不同 UTC 偏移表示可以互换；覆盖是否完整是可以更正的事实。"""
    if window is None:
        return None
    return moment(window["from"]), moment(window["to"])


def record(store, args, data):
    require(args.task or args.action == "record" and args.observation, "验证必须关联 Task。", "TASK_REQUIRED")
    task = store.get(args.task, "task") if args.task else None
    if task:
        require(task["status"] not in ("cancelled", "done"), "任务已结束。", "READ_ONLY")
    env = args.env or (task and task.get("env"))
    require(env in ENVIRONMENTS, "需要明确环境。")
    candidate = label(args.candidate or (task and task.get("candidate")))
    if args.suite:
        require(not args.case, "套件和单项用例不能同时指定。")
        cases = pinned(store, args.suite, "suite")["cases"]
    else:
        cases = args.case
    require(len(set(cases)) == len(cases), "重复用例。")
    definitions = {ref: pinned(store, ref)["rules"] for ref in cases}
    runner = runner_for(definitions)
    for ref in cases:
        require(store.get(ref.partition("@")[0])["status"] != "retired",
                "已停用的用例仅可查询历史。", "INVALID_STATE")
    if task:
        for ref in cases:
            owners = store.get(ref.partition("@")[0])["repos"]
            require(set(owners).issubset(task["repos"]), "用例超出任务的仓库范围。")
    source = "reported"
    baseline = label(args.baseline) if args.baseline else None
    config = label(args.config)
    comparisons = {}
    dataset = None
    window = None
    if args.action == "run":
        require(cases and baseline and env in ("local", "test") and not data,
                "离线回测需要用例、基线和 local/test 环境。")
        require(task["type"] == "replay" and candidate != baseline, "只有回测任务可使用离线数据，候选须与基线不同。")
        # 只取已评审配置中的聚合样本。严禁将用户输入作为路径或命令执行。
        dataset = label(args.dataset)
        replay = read(store.home / "config" / "replays" / (dataset + ".json"))
        data = json.loads(replay)
        fields(data, ("config", "versions"))
        require(data["config"] == config, "环境配置不一致。")
        versions = data["versions"]
        require(baseline in versions and candidate in versions, "基线或候选版本缺失。", "UNAVAILABLE")
        source = "fixture"
        config = config + "-" + digest(data)[:16]
        comparisons = {key: measure(rule, fixture_sample(versions[baseline], key, rule))
                       for key, rule in definitions.items()}
        samples = {key: fixture_sample(versions[candidate], key, rule) for key, rule in definitions.items()}
    else:
        fields(data, ("samples", "summary", "window"))
        if "window" in data:
            window = data["window"]
            fields(window, ("from", "to", "coverage"))
            start, end = moment(window.get("from")), moment(window.get("to"))
            require(start < end <= datetime.now(timezone.utc) and type(window.get("coverage")) is bool,
                    "巡检窗口或覆盖标记无效。")
        samples = data.get("samples", {})
        fields(samples, cases)
        if "summary" in data:
            # 只允许短的分类代码，避免把原始响应或日志放入 Git。
            require(data["summary"] in ("smoke", "inspection", "review", "blocked", "observation"),
                    "summary 仅接受预定义的摘要分类。")
        require(cases or "summary" in data, "请指定用例或摘要分类。")
    results = {key: measure(rule, samples.get(key, {})) for key, rule in definitions.items()}
    states = {item["status"] for item in results.values()}
    states.update(r["status"] for r in comparisons.values() if r["status"] in ("error", "unknown"))
    if window and not window["coverage"]:
        states.add("unknown")
    if data.get("summary") == "blocked":
        states.add("error")
    status = next((s for s in ("error", "unknown", "fail") if s in states), "pass" if states else "unknown")
    links = ([task["id"]] if task else []) + cases + ([args.suite] if args.suite else [])
    supersedes = args.supersedes
    acceptance_rev = task["acceptance_rev"] if task else None
    if supersedes:
        old = store.get(supersedes, "verify")
        require(old["task"] == args.task and old["candidate"] == candidate and old["env"] == env
                and old["acceptance_rev"] == acceptance_rev and old["dataset"] == dataset
                and period(old.get("window")) == period(window)
                and set(old["results"]) == set(cases) and old["source"] == source
                and old["suite"] == args.suite and old["config"] == config and old["baseline"] == baseline,
                "只能更正相同范围的结果。")
        require(not store.find("verify", field="supersedes", value=supersedes), "已存在更正记录。", "CONFLICT")
        links.append(supersedes)
    return dict(title=f"{env} · {candidate} · {data.get('summary', runner)}", status=status,
                task=args.task, dataset=dataset, window=window, links=links, results=results, baseline_results=comparisons, source=source,
                candidate=candidate, baseline=baseline, suite=args.suite, env=env, runner=runner,
                config=config, supersedes=supersedes, executed=now(), repos=task["repos"] if task else [],
                acceptance_rev=acceptance_rev)


def compare(a, b):
    keys = ("env", "runner", "config", "suite", "baseline", "source", "repos", "dataset")
    differences = [k for k in keys if a[k] != b[k]]
    if set(a["results"]) != set(b["results"]) or not a["results"]:
        differences.append("cases")
    require(not differences, "比较口径不一致。", "NOT_COMPARABLE", differences=differences)
    delta = {}
    checks = {}
    for ref, left in a["results"].items():
        right = b["results"][ref]
        require(left["rule"] == right["rule"]
                and a["status"] not in ("unknown", "error") and b["status"] not in ("unknown", "error"),
                "用例规则变化或证据不足。", "NOT_COMPARABLE")
        if left["rule"].get("runner") == CHECKLIST:
            checks[ref] = dict(before=left["status"], after=right["status"])
            continue
        require("rate" in left and "rate" in right, "缺少样本比例。", "NOT_COMPARABLE")
        delta[ref] = {"before": left["rate"], "after": right["rate"],
                      "delta": right["rate"] - left["rate"]}
    return dict(before=a["candidate"], after=b["candidate"], rates=delta, checks=checks)


def valid_replay(store, run):
    """重新计算固定样本，历史用例、套件或输入变化后，旧结果只能参考。"""
    try:
        dataset = label(run["dataset"])
        data = json.loads(read(store.home / "config" / "replays" / (dataset + ".json")))
        definitions = {ref: pinned(store, ref)["rules"] for ref in run["results"]}
        if run["runner"] != runner_for(definitions) or run["config"] != data["config"] + "-" + digest(data)[:16]:
            return False
        if run["suite"] and set(pinned(store, run["suite"], "suite")["cases"]) != set(run["results"]):
            return False
        for ref, item in run["results"].items():
            rule = definitions[ref]
            def evaluate(version):
                return measure(rule, fixture_sample(data["versions"][version], ref, rule))
            candidate = evaluate(run["candidate"])
            baseline = evaluate(run["baseline"])
            if (candidate != item or candidate["status"] != "pass" or baseline != run["baseline_results"][ref]
                    or baseline["status"] not in ("fail", "pass")):
                return False
        return True
    except (Error, OSError, ValueError, KeyError, TypeError):
        return False


def effective_runs(results):
    """先收集整条替代链，再排除旧记录。保留历史查询及原来的时间顺序。"""
    replaced = {run["supersedes"] for run in results if run.get("supersedes")}
    return [run for run in results if run["id"] not in replaced]


def check(store, task):
    task = levels.view(task)
    reqs = levels.requirements(task)
    req_set = set(reqs)
    gaps = []
    plans = {}
    delivery_task = task["type"] == "delivery"
    need_plan = "confirmed_plan" in req_set
    if "gate" in req_set:
        from . import delivery
        delivery.check(store, task, gaps)
    if "acceptance" in req_set and task.get("default_acceptance"):
        gaps.append("missing_acceptance")
    results = store.find("verify", linked=task["id"])
    # 阻塞可能不带任何用例。它使同一次验收此前所有通过记录失效。
    results = [v for v in results if v["source"] != "gate" and (not task.get("candidate") or v["candidate"] == task["candidate"])
               and v["env"] == task["env"] and v["acceptance_rev"] == task["acceptance_rev"]]
    results = effective_runs(results)
    # 同一候选的无用例阻塞令更早的证据失效。带用例的阻塞须逐项重跑或更正。
    passed = {}
    cutoff = set()
    current = []
    for item in results:
        version = (item["candidate"], period(item.get("window")))
        if version in cutoff:
            continue
        refs = set(item["results"])
        if item["status"] == "error":
            if not refs:
                cutoff.add(version)
            # 无用例的阻塞只能显式更正，不能被任意一个通过项抵消。
            if not refs or not refs.issubset(passed.get(version, set())):
                if "blocked_run" not in gaps:
                    gaps.append("blocked_run")
        elif item["status"] == "pass":
            passed.setdefault(version, set()).update(refs)
        current.append(item)
    results = current
    required = task["cases"]
    if delivery_task:
        # 临时追加的检查不要求单独签收，但同一版本最近一次未通过时仍阻止交付。
        seen = set(required)
        for run in results:
            for ref, outcome in run["results"].items():
                if ref not in seen and outcome["status"] != "pass":
                    gaps.append(ref + ":" + outcome["status"])
                seen.add(ref)
    matched = {}
    confirmations = []
    replay_ids = set()
    has_window = False
    joint_case = False
    for link in task["links"]:
        try:
            if link in task.get("suites", []):
                require(set(pinned(store, link, "suite")["cases"]).issubset(required), "套件用例与任务不一致。")
            elif "@" in link:
                case = pinned(store, link)
                if link in required:
                    if case["rules"].get("hours"):
                        has_window = True
                    if "cross_repo_case" in req_set and not joint_case:
                        owners = store.get(link.partition("@")[0], "case")["repos"]
                        joint_case = set(owners) == set(task["repos"])
            else:
                linked = store.get(link)
                if linked["kind"] == "plan":
                    if linked["repos"] and not set(linked["repos"]).issubset(task["repos"]):
                        if need_plan:
                            gaps.append(link + ":plan_out_of_scope")
                    elif linked["status"] == "confirmed" or (task["status"] == "done" and linked["status"] == "archived"):
                        plans[link] = linked["version"]
                    elif need_plan:
                        gaps.append(link + ":unconfirmed_plan")
        except Error:
            gaps.append(link + ":missing_reference")
    if "cross_repo_case" in req_set and not joint_case:
        gaps.append("missing_cross_repo_case")
    if "deployment" in req_set and not task.get("deployment"):
        gaps.append("missing_deployment")
    if "production_window" in req_set:
        if task["env"] != "prod" or task["status"] not in ("observing", "done"):
            gaps.append("not_observing_production")
        if not has_window:
            gaps.append("missing_production_window")
    if need_plan and not plans:
        gaps.append("missing_confirmed_plan")
    if task.get("blocker"):
        gaps.append("blocked")
    if "conclusion" in req_set:
        if not task.get("conclusion"):
            gaps.append("missing_conclusion")
    else:
        if not task.get("candidate"):
            gaps.append("missing_candidate")
        if "case" in req_set and not required:
            gaps.append("missing_cases")
        if task["status"] not in ("verifying", "observing", "done"):
            gaps.append("not_verifying")
        deployed_instants = set()
        obs_windows = set()
        for ref in required:
            last = next((v for v in results if ref in v["results"]), None)
            if last is None:
                gaps.append(ref + ":missing_evidence")
                continue
            matched[ref] = last["id"]
            try:
                rule = pinned(store, ref)["rules"]
                require(last["results"][ref] == measure(rule, last["results"][ref]["sample"]),
                        "历史判据不再匹配。")
            except (Error, KeyError, TypeError):
                gaps.append(ref + ":stale_rule")
                continue
            if rule.get("hours"):
                sample = last["results"][ref]["sample"]
                if all(k in sample for k in ("deployed", "from", "to")):
                    deployed_instants.add(moment(sample["deployed"]))
                    obs_windows.add((moment(sample["from"]), moment(sample["to"])))
            if last["results"][ref]["status"] != "pass" or last["status"] != "pass":
                gaps.append(ref + ":" + last["status"])
            elif task["type"] == "replay" and last["source"] == "fixture":
                if last["id"] not in replay_ids and not valid_replay(store, last):
                    gaps.append(ref + ":stale_replay")
                replay_ids.add(last["id"])
            else:
                confirmations.append(ref)
        if len(deployed_instants) > 1:
            gaps.append("inconsistent_deployment")
        if len(obs_windows) > 1:
            gaps.append("inconsistent_window")
        if task.get("deployment") and deployed_instants:
            try:
                dep_at = moment(task["deployment"]["at"])
            except (Error, KeyError, TypeError):
                if "invalid_deployment_proof" not in gaps:
                    gaps.append("invalid_deployment_proof")
            else:
                if any(inst != dep_at for inst in deployed_instants):
                    gaps.append("deployment_mismatch")
        if task["type"] == "replay" and len(set(matched.values())) > 1:
            gaps.append("inconsistent_runs")
    review = None
    if confirmations and not gaps:
        # 人工验收由独立维护的确认记录绑定任务、判据和确切证据。CLI 不提供批准参数。
        review = digest([task["id"], task["candidate"], task["env"], task["acceptance"],
                         task["acceptance_rev"], task.get("scope_rev", 0), task["repos"], matched, plans, task.get("gates"),
                         task.get("code_review"), task.get("deployment"), task["level"], task["risk_factors"],
                         [digest(store.get(uid)) for uid in sorted(set(matched.values()))]])
        path = safe(store.home / "config" / "reviews" / (task["id"] + ".json"))
        if not path.is_file() or json.loads(read(path)) != {"digest": review}:
            gaps.extend(ref + ":needs_confirmation" for ref in confirmations)
    if task["status"] == "cancelled":
        gaps.append("cancelled")
    return dict(ready=not gaps, level=task["level"], requirements=reqs, reasons=levels.reasons(task),
                gaps=gaps, gates=task.get("gates", {}), evidence=matched, review_digest=review)
