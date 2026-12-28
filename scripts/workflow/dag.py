"""极薄 Task DAG 校验、依赖门禁与队列/急刹信号派生（纯标准库，微内核不可绕过不变量）。"""
import heapq
import re

from . import registry
from .core import CLOSED, Error, require

TASK_ID_RE = re.compile(r"^TASK-[a-f0-9]{12}$")
PLAN_ID_RE = re.compile(r"^PLAN-[a-f0-9]+$")


def _linked_plan_ids(task):
    """从 task.links 提取去重保序的 PLAN-<hex> 基础 ID（兼容带 @<ver> 后缀）。"""
    out = []
    for ref in (task.get("links") or ()):
        if not isinstance(ref, str):
            continue
        base = ref.partition("@")[0].strip()
        if PLAN_ID_RE.fullmatch(base) and base not in out:
            out.append(base)
    return out


def parse_depends_on(raw):
    """解析并规范化 depends_on 列表（支持逗号分隔或重复传参），去重保序。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out = []
    for item in items:
        require(isinstance(item, str), f"依赖任务 ID 必须是字符串（收到 {item!r}）。")
        parts = [p.strip() for p in item.split(",")]
        require(parts and all(parts), f"依赖任务 ID 不能为空（收到 {item!r}）。")
        for tok in parts:
            require(
                bool(TASK_ID_RE.fullmatch(tok)),
                f"依赖任务 ID 格式无效（收到 {tok!r}）：须为 TASK-xxxxxxxxxxxx。",
                expected_pattern=TASK_ID_RE.pattern,
            )
            if tok not in out:
                out.append(tok)
    return out


def _rework_limit_warning(task, work=None):
    if not task.get("code_review") and not task.get("_blocked_review_bindings"):
        return None
    for ext in registry.cli_extensions():
        fn = ext.get("rework_fuse_warning")
        if fn:
            warn = fn(task, work)
            if warn:
                return warn
    return None


def dependents_of(store, task_id):
    return [row[0] for row in store.db.execute("SELECT src FROM deps WHERE dst=? ORDER BY src", (task_id,))]


def active_dependents_of(store, task_id):
    impacted = []
    for src in dependents_of(store, task_id):
        try:
            doc = store.get(src, "task")
        except Error:
            continue
        if doc["status"] not in CLOSED:
            impacted.append(dict(id=doc["id"], title=doc.get("title", ""), status=doc["status"], rev=doc.get("rev")))
    return impacted


def _find_cycle_from(adj, start):
    visited = set()
    for first in adj.get(start, ()):
        if first == start:
            return [start, start]
        stack = [(first, [start, first])]
        while stack:
            node, path = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            for nxt in adj.get(node, ()):
                if nxt == start:
                    return path + [start]
                if nxt not in visited:
                    stack.append((nxt, path + [nxt]))
    return None


def validate_depends_on(store, task_id, raw_deps, *, existing=()):
    """在锁内刷新索引后校验依赖合法性（格式、同 Work 存在性、禁自依赖、禁新建 cancelled 依赖与 DFS 环检测）。"""
    deps = parse_depends_on(raw_deps)
    if not deps:
        return []
    if hasattr(store, "refresh"):
        store.refresh()
    existing_set = set(existing)
    for dep_id in deps:
        if task_id is not None and dep_id == task_id:
            raise Error("CONFLICT", f"任务不能依赖自身：{dep_id}。", cycle=[task_id, task_id])
        dep = store.get(dep_id, "task")
        if dep_id not in existing_set:
            require(dep["status"] != "cancelled", f"不能新建对已取消任务 {dep_id} 的依赖。", "INVALID_STATE")
    if task_id is not None:
        adj = {}
        for src, dst in store.db.execute("SELECT src, dst FROM deps"):
            adj.setdefault(src, []).append(dst)
        adj[task_id] = list(deps)
        cycle = _find_cycle_from(adj, task_id)
        if cycle:
            raise Error("CONFLICT", f"检测到任务依赖环：{' -> '.join(cycle)}。", cycle=cycle)
    return deps


def evaluate_dependencies(store, task):
    """评估任务依赖与关联方案确认状态；无 depends_on 且无 PLAN-* 关联时 O(1) 短路。"""
    deps = list(task.get("depends_on") or ())
    plan_ids = _linked_plan_ids(task)
    if not deps and not plan_ids:
        return dict(depends_on=[], blocked_by=[], ready=True, gaps=[])
    blocked_by, gaps = [], []
    for dep_id in deps:
        try:
            dep = store.get(dep_id, "task")
        except Error:
            blocked_by.append(dict(id=dep_id, status=None, reason="missing_dependency"))
            gaps.append(f"dep:{dep_id}:missing_dependency")
            continue
        status = dep["status"]
        if status == "done":
            continue
        reason = "upstream_cancelled" if status == "cancelled" else "pending"
        blocked_by.append(dict(id=dep_id, title=dep.get("title", ""), status=status, reason=reason))
        gaps.append(f"dep:{dep_id}:{reason}")
    for plan_id in plan_ids:
        try:
            plan = store.get(plan_id, "plan")
        except Error:
            continue
        if plan.get("status") == "draft":
            blocked_by.append(dict(
                id=plan_id,
                title=plan.get("title", ""),
                status="draft",
                reason="plan_unconfirmed",
            ))
            gaps.append(f"plan:{plan_id}:plan_unconfirmed")
    return dict(depends_on=deps, blocked_by=blocked_by, ready=not blocked_by, gaps=gaps)


def require_dependencies_done(store, task, *, operation=None, action=None):
    """不可绕过依赖与方案确认门禁：任一上游未 done 或关联方案未 confirm 时立即硬阻断。"""
    ev = evaluate_dependencies(store, task)
    if ev["ready"]:
        return
    desc = ", ".join(f"{b['id']}({b['status'] or 'missing'})" for b in ev["blocked_by"])
    all_plan_unconfirmed = all(b.get("reason") == "plan_unconfirmed" for b in ev["blocked_by"])
    has_plan_unconfirmed = any(b.get("reason") == "plan_unconfirmed" for b in ev["blocked_by"])
    reason = "PLAN_UNCONFIRMED" if all_plan_unconfirmed else "UPSTREAM_UNFINISHED"
    details = dict(reason=reason, blocked_by=ev["blocked_by"])
    if operation:
        details["operation"] = operation
    if action:
        details["action"] = action
    if all_plan_unconfirmed:
        msg = f"关联方案尚在草稿阶段（draft）未确认（{desc}），禁止推进或执行操作；请先执行 plan confirm 确认方案后自动解锁。"
    elif has_plan_unconfirmed:
        msg = f"关联方案未确认且前置依赖任务未完成（{desc}），禁止继续推进或执行操作；请先执行 plan confirm 并完成上游任务。"
    else:
        msg = f"前置依赖任务未完成（{desc}），禁止继续推进或执行操作；请先完成上游任务或显式解除依赖。"
    raise Error("INCOMPLETE", msg, **details)


def stall_reasons(store, task, *, dep_eval=None, work=None):
    """纯派生停机/急刹信号，零新增持久化字段。"""
    if task.get("status") in CLOSED:
        return []
    reasons = []
    warn = _rework_limit_warning(task, work=work)
    if warn:
        reasons.append("rework_limit_fused")
    if task.get("blocker") and (not warn or task["blocker"] != warn):
        reasons.append("task_blocked")
    rechecks = task.get("gate_rechecks") or {}
    if any(isinstance(v, dict) and v.get("status") == "failed" for v in rechecks.values()):
        reasons.append("failed_gate")
    ev = evaluate_dependencies(store, task) if dep_eval is None else dep_eval
    for item in ev["blocked_by"]:
        if item["reason"] in ("upstream_cancelled", "missing_dependency") and item["reason"] not in reasons:
            reasons.append(item["reason"])
    return reasons


def _reverse_active_graph(store):
    rev_adj = {}
    for src, dst in store.db.execute("SELECT src, dst FROM deps"):
        rev_adj.setdefault(dst, []).append(src)
    placeholders = ",".join("?" for _ in CLOSED)
    active_ids = {
        row[0] for row in store.db.execute(
            f"SELECT uid FROM docs WHERE kind='task' AND status NOT IN ({placeholders})",
            tuple(sorted(CLOSED)),
        )
    }
    return rev_adj, active_ids


def attach_task_fields(store, target, doc):
    """向 task show（单条或批量）附加非空 depends_on / blocked_by / dependents。"""
    ev = evaluate_dependencies(store, doc)
    if ev["depends_on"]:
        target["depends_on"] = ev["depends_on"]
    if ev["blocked_by"]:
        target["blocked_by"] = ev["blocked_by"]
    dpts = dependents_of(store, doc["id"])
    if dpts:
        target["dependents"] = dpts
    return target


def _impacted_downstream_count(task_id, rev_adj, active_ids):
    seen, stack = set(), list(rev_adj.get(task_id, ()))
    while stack:
        cur = stack.pop()
        if cur == task_id or cur in seen or cur not in active_ids:
            continue
        seen.add(cur)
        stack.extend(rev_adj.get(cur, ()))
    return len(seen)


def _classify_task(store, task, rev_adj, active_ids, *, work=None):
    ev = evaluate_dependencies(store, task)
    stalls = stall_reasons(store, task, dep_eval=ev, work=work)
    impacted = _impacted_downstream_count(task["id"], rev_adj, active_ids) if stalls else 0
    return ev, stalls, impacted


def _task_sort_key(task):
    return (task.get("created") or "", task.get("id") or "")


def _topo_sort_tasks(tasks):
    """按 DAG 拓扑序（上游前置在前、下游依赖在后）排序；平局按 (created, id) 升序，环/孤立兜底升序追加。"""
    if len(tasks) <= 1:
        return list(tasks)
    by_id = {task["id"]: task for task in tasks}
    in_degree = {tid: 0 for tid in by_id}
    children = {tid: [] for tid in by_id}
    for tid, task in by_id.items():
        seen_ups = set()
        for dep_id in (task.get("depends_on") or ()):
            if dep_id in by_id and dep_id != tid and dep_id not in seen_ups:
                seen_ups.add(dep_id)
                in_degree[tid] += 1
                children[dep_id].append(tid)
    heap = [(_task_sort_key(by_id[tid]), tid) for tid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)
    ordered = []
    visited = set()
    while heap:
        _, tid = heapq.heappop(heap)
        if tid in visited:
            continue
        visited.add(tid)
        ordered.append(by_id[tid])
        for child_id in children[tid]:
            in_degree[child_id] -= 1
            if in_degree[child_id] == 0:
                heapq.heappush(heap, (_task_sort_key(by_id[child_id]), child_id))
    if len(ordered) < len(by_id):
        rest = [by_id[tid] for tid in by_id if tid not in visited]
        rest.sort(key=_task_sort_key)
        ordered.extend(rest)
    return ordered


def _partition_dag(store, tasks, *, work=None, include_nodes=False):
    ordered = _topo_sort_tasks(tasks)
    rev_adj, active_ids = _reverse_active_graph(store)
    done = cancelled = 0
    ready_tasks, blocked_tasks, stalled_tasks, nodes = [], [], [], []
    plan_progress = {}
    for task in ordered:
        ev, stalls, impacted = _classify_task(store, task, rev_adj, active_ids, work=work)
        status = task["status"]
        if status == "done":
            dag_state = "done"
        elif status == "cancelled":
            dag_state = "cancelled"
        elif stalls:
            dag_state = "stalled"
        elif not ev["ready"]:
            dag_state = "blocked"
        else:
            dag_state = "ready"
        plan_ids = _linked_plan_ids(task)
        for pid in plan_ids:
            prog = plan_progress.get(pid)
            if prog is None:
                prog = dict(total=0, done=0, ready=0, blocked=0, stalled=0, current=None)
                plan_progress[pid] = prog
            prog["total"] += 1
            if dag_state == "done":
                prog["done"] += 1
            elif dag_state == "stalled":
                prog["stalled"] += 1
            elif dag_state == "blocked":
                prog["blocked"] += 1
            elif dag_state == "ready":
                prog["ready"] += 1
                if prog["current"] is None:
                    prog["current"] = dict(id=task["id"], title=task["title"])
        base = dict(id=task["id"], title=task["title"], status=status)
        if include_nodes:
            node = dict(base, dag_state=dag_state)
            if ev["depends_on"]:
                node["depends_on"] = ev["depends_on"]
            if ev["blocked_by"]:
                node["blocked_by"] = ev["blocked_by"]
            dpts = dependents_of(store, task["id"])
            if dpts:
                node["dependents"] = dpts
            if stalls:
                node["stall_reasons"] = stalls
                node["impacted_downstream_count"] = impacted
                if task.get("blocker"):
                    node["blocker"] = task["blocker"]
            nodes.append(node)
        if status == "done":
            done += 1
            continue
        if status == "cancelled":
            cancelled += 1
            continue
        if stalls:
            stalled_tasks.append(dict(base, stall_reasons=stalls, blocker=task.get("blocker") or None,
                                      impacted_downstream_count=impacted))
        if not ev["ready"]:
            entry = dict(base, depends_on=ev["depends_on"], blocked_by=ev["blocked_by"])
            if plan_ids:
                entry["plan_ids"] = plan_ids
            blocked_tasks.append(entry)
        elif not stalls:
            entry = dict(base, depends_on=ev["depends_on"]) if ev["depends_on"] else dict(base)
            if plan_ids:
                entry["plan_ids"] = plan_ids
            ready_tasks.append(entry)
    return dict(
        total=len(ordered), done=done, cancelled=cancelled,
        ready_tasks=ready_tasks, blocked_tasks=blocked_tasks,
        stalled_tasks=stalled_tasks, nodes=nodes,
        plan_progress=plan_progress,
    )


def summarize_dag_with_plans(store, tasks, *, work=None):
    """一次遍历同时生成 dashboard 顶层 dag 队列与各 Plan 的轻量 dag_progress。"""
    part = _partition_dag(store, tasks, work=work, include_nodes=False)
    dag_out = dict(
        ready_tasks=part["ready_tasks"],
        blocked_tasks=part["blocked_tasks"],
        stalled_tasks=part["stalled_tasks"],
        escalation_needed=bool(part["stalled_tasks"]),
    )
    return dag_out, part["plan_progress"]


def summarize_dag(store, tasks, *, work=None):
    """生成 dashboard 顶层 dag 队列与急刹汇总。"""
    dag_out, _ = summarize_dag_with_plans(store, tasks, work=work)
    return dag_out


def summarize_plan_dag(store, tasks, *, work=None):
    """生成 plan show（仅 default 视图）关联任务的 dag_summary。"""
    part = _partition_dag(store, tasks, work=work, include_nodes=True)
    return dict(
        total=part["total"], done=part["done"], cancelled=part["cancelled"],
        all_done=(part["total"] > 0 and part["done"] == part["total"]),
        ready=[t["id"] for t in part["ready_tasks"]],
        blocked=[t["id"] for t in part["blocked_tasks"]],
        stalled=[t["id"] for t in part["stalled_tasks"]],
        escalation_needed=bool(part["stalled_tasks"]),
        nodes=part["nodes"],
    )


def doctor_check_dag(store):
    """静态检查 deps 表中的悬空依赖引用与依赖环。"""
    broken = [
        [src, dst]
        for src, dst in store.db.execute(
            "SELECT src, dst FROM deps WHERE dst NOT IN (SELECT uid FROM docs WHERE kind='task')"
        )
    ]
    require(not broken, "存在无法解析的任务依赖（depends_on）。", "INVALID_DATA", missing_dependencies=broken)
    adj = {}
    for src, dst in store.db.execute("SELECT src, dst FROM deps ORDER BY src, dst"):
        adj.setdefault(src, []).append(dst)
    color = {}
    for start in sorted(adj):
        if color.get(start, 0) != 0:
            continue
        color[start] = 1
        path = [start]
        stack = [(start, iter(adj.get(start, ())))]
        while stack:
            node, it = stack[-1]
            try:
                nxt = next(it)
            except StopIteration:
                color[node] = 2
                path.pop()
                stack.pop()
                continue
            state = color.get(nxt, 0)
            if state == 1:
                cycle = path[path.index(nxt):] + [nxt]
                raise Error("INVALID_DATA", f"检测到任务依赖环：{' -> '.join(cycle)}。", cycle=cycle)
            if state == 0:
                color[nxt] = 1
                path.append(nxt)
                stack.append((nxt, iter(adj.get(nxt, ()))))
