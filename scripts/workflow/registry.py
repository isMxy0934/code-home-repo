"""工作流微内核注册表：领域无关的阶段、任务类型、门禁、准备器与受信任扩展钩子注册中心。"""
from dataclasses import dataclass, field
import re

from . import core
from .core import CLOSED, Error, brief, require, text

IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
GUARD_SCOPES = frozenset(("create", "enter", "complete"))

_GUARDS = {}
_GUARD_SCOPES = {}
_GUARD_CONFIG_VALIDATORS = {}
_PREPARES = {}
_WORKFLOWS = {}
_HOOKS = {
    "workflow_validator": [],
    "policy_provider": [],
    "view": [],
    "extend_repos": [],
    "advance": [],
    "complete": [],
    "check": [],
    "doctor": [],
    "issue_resolver": [],
    "cli": [],
}
_EXT_LOADED = False


def ensure_extensions():
    """显式加载受信任内置扩展（幂等、防重入，绝不动态执行 packs/ 或 work/）。"""
    global _EXT_LOADED
    if _EXT_LOADED:
        return
    _EXT_LOADED = True
    from . import ext
    ext.load_builtin_extensions()


def valid_identifier(value, label="标识符"):
    require(isinstance(value, str) and bool(IDENTIFIER.fullmatch(value)), f"{label}格式无效。")
    return value


@dataclass(frozen=True)
class StageSpec:
    name: str
    label: str = ""
    next: tuple = None
    human_gate: bool = False
    allow_complete: bool = False
    enter_guards: tuple = ()
    enter_prepare: tuple = ()
    skills: tuple = ()


@dataclass(frozen=True)
class TaskTypeSpec:
    name: str
    initial_stage: str = "active"
    stages: dict = field(default_factory=dict)
    stage_aliases: dict = field(default_factory=dict)
    requires_resource: bool = True
    create_guards: tuple = ()
    create_prepare: tuple = ()
    complete_guards: tuple = ()
    guard_config: dict = field(default_factory=dict)
    default_acceptance: str = None
    requirements_fn: object = None
    reasons_fn: object = None

    def has_guard(self, name):
        return name in self.create_guards or name in self.complete_guards

    def has_prepare(self, name):
        return name in self.create_prepare

    def resolve_stage_name(self, stage):
        return self.stage_aliases.get(stage, stage)

    def resolve_stage(self, stage):
        return self.stages.get(self.resolve_stage_name(stage))

    def validate_stage(self, stage):
        resolved = self.resolve_stage_name(stage)
        require(resolved in self.stages, f"不支持的阶段：{stage}。")
        return self.stages[resolved]

    def validate_transition(self, current, target):
        target_spec = self.validate_stage(target)
        cur_name = self.resolve_stage_name(current)
        if target_spec.name == cur_name:
            return target_spec
        cur_spec = self.stages.get(cur_name)
        if cur_spec is not None and cur_spec.next is not None:
            require(target_spec.name in cur_spec.next, "不允许这一阶段转换。", "INVALID_STATE")
        return target_spec


@dataclass(frozen=True)
class AutonomySpec:
    mode: str = "supervised"
    target_branch: str = None
    protected_paths: tuple = ()

    def to_payload(self):
        if self.mode == "supervised":
            out = {"mode": "supervised"}
            if self.protected_paths:
                out["protected_paths"] = list(self.protected_paths)
            return out
        return {
            "mode": self.mode,
            "target_branch": self.target_branch,
            "protected_paths": list(self.protected_paths),
        }


@dataclass(frozen=True)
class WorkflowSpec:
    pack: str
    default_task_type: str
    entities: tuple
    task_types: dict
    immutable_guards: dict = field(default_factory=dict)
    autonomy: AutonomySpec = field(default_factory=AutonomySpec)
    description: str = ""

    def task_type(self, name):
        require(isinstance(name, str) and name in self.task_types, f"不支持的任务类型：{name}。")
        return self.task_types[name]


def register_guard(name, fn, scopes=("create", "enter", "complete"), config_validator=None):
    valid_identifier(name, "门禁检查器名")
    require(callable(fn), "门禁检查器必须可调用。", "INVALID_DATA")
    scope_set = frozenset(scopes)
    require(scope_set and scope_set <= GUARD_SCOPES, f"门禁检查器 {name} 作用域无效。", "INVALID_DATA")
    if config_validator is not None:
        require(callable(config_validator), f"门禁检查器 {name} 的参数校验器必须可调用。", "INVALID_DATA")
        _GUARD_CONFIG_VALIDATORS[name] = config_validator
    else:
        _GUARD_CONFIG_VALIDATORS.pop(name, None)
    _GUARDS[name] = fn
    _GUARD_SCOPES[name] = scope_set
    return fn


def get_guard(name, *, scope=None):
    ensure_extensions()
    require(name in _GUARDS, f"未注册的门禁检查器：{name}。", "INVALID_DATA")
    if scope is not None:
        require(scope in _GUARD_SCOPES[name],
                f"门禁检查器 {name} 不支持挂载到 {scope} 阶段。", "INVALID_DATA")
    return _GUARDS[name]


def register_prepare(name, fn):
    valid_identifier(name, "准备器名")
    require(callable(fn), "准备器必须可调用。", "INVALID_DATA")
    _PREPARES[name] = fn
    return fn


def get_prepare(name):
    ensure_extensions()
    require(name in _PREPARES, f"未注册的准备器：{name}。", "INVALID_DATA")
    return _PREPARES[name]


def run_guards(names, ctx, *, scope=None):
    for name in names:
        get_guard(name, scope=scope)(ctx)


def run_prepares(names, ctx):
    for name in names:
        get_prepare(name)(ctx)


def register_extension(*, workflow_validator=None, policy_provider=None, view=None,
                       extend_repos=None, advance=None, complete=None, check=None,
                       doctor=None, issue_resolver=None, cli=None):
    """统一注册一个受信任内置扩展的生命周期钩子与 CLI 挂载点。"""
    mapping = {
        "workflow_validator": workflow_validator,
        "policy_provider": policy_provider,
        "view": view,
        "extend_repos": extend_repos,
        "advance": advance,
        "complete": complete,
        "check": check,
        "doctor": doctor,
        "issue_resolver": issue_resolver,
        "cli": cli,
    }
    for key, val in mapping.items():
        if val is not None:
            if key in ("workflow_validator", "policy_provider"):
                require(callable(val), f"{key} 必须可调用。", "INVALID_DATA")
            _HOOKS[key].append(val)


def register_workflow_validator(fn):
    require(callable(fn), "工作流校验器必须可调用。", "INVALID_DATA")
    _HOOKS["workflow_validator"].append(fn)
    return fn


def register_policy_provider(fn):
    require(callable(fn), "策略提供器必须可调用。", "INVALID_DATA")
    _HOOKS["policy_provider"].append(fn)
    return fn


def resolve_policy(name, complete_guards, create_prepare):
    ensure_extensions()
    for provider in _HOOKS["policy_provider"]:
        res = provider(name, complete_guards, create_prepare)
        if res is not None:
            return res
    return None


def register_view_hook(fn):
    _HOOKS["view"].append(fn)
    return fn


def apply_view(doc, work=None):
    ensure_extensions()
    for hook in _HOOKS["view"]:
        doc = hook(doc, work)
    return doc


def register_extend_repos_hook(fn):
    _HOOKS["extend_repos"].append(fn)
    return fn


def run_extend_repos_hooks(store, doc, added, spec):
    ensure_extensions()
    for hook in _HOOKS["extend_repos"]:
        hook(store, doc, added, spec)


def register_advance_hook(fn):
    _HOOKS["advance"].append(fn)
    return fn


def run_advance_hooks(phase, ctx):
    ensure_extensions()
    for hook in _HOOKS["advance"]:
        hook(phase, ctx)


def register_complete_hook(fn):
    _HOOKS["complete"].append(fn)
    return fn


def run_complete_hooks(store, doc, args, spec):
    ensure_extensions()
    for hook in _HOOKS["complete"]:
        hook(store, doc, args, spec)


def register_check_hook(fn):
    _HOOKS["check"].append(fn)
    return fn


def run_check_hooks(phase, ctx):
    ensure_extensions()
    for hook in _HOOKS["check"]:
        hook(phase, ctx)


def register_doctor_hook(fn):
    _HOOKS["doctor"].append(fn)
    return fn


def run_doctor_hooks(work):
    ensure_extensions()
    for hook in _HOOKS["doctor"]:
        hook(work)


def register_issue_resolver_hook(fn):
    _HOOKS["issue_resolver"].append(fn)
    return fn


def is_resolving_task(wf, tspec):
    ensure_extensions()
    for hook in _HOOKS["issue_resolver"]:
        verdict = hook(wf, tspec)
        if verdict is not None:
            return verdict
    return True


def register_cli_extension(ext_cfg):
    _HOOKS["cli"].append(ext_cfg)
    return ext_cfg


def cli_extensions():
    ensure_extensions()
    return tuple(_HOOKS["cli"])


def task_requirements(task, work=None):
    spec = task_type_for(task, work)
    if spec.requirements_fn:
        return spec.requirements_fn(task, work)
    return ["conclusion"]


def task_reasons(task, work=None):
    spec = task_type_for(task, work)
    notes = spec.reasons_fn(task, work) if spec.reasons_fn else []
    reqs = task_requirements(task, work)
    return dict(
        level=task.get("level", "light"),
        risk_factors=sorted(task.get("risk_factors", [])),
        plan_required=("confirmed_plan" in spec.complete_guards or "confirmed_plan" in reqs),
        summary=notes,
    )


def validate_workflow_spec(spec, *, base=None):
    ensure_extensions()
    valid_identifier(spec.pack, "Pack 名称")
    require(spec.task_types and spec.default_task_type in spec.task_types,
            "Workflow 缺少有效的 default_task_type。", "INVALID_DATA")
    require(set(spec.immutable_guards) <= set(spec.task_types),
            "Workflow 不允许删除受不可降级门禁保护的任务类型。", "INVALID_DATA")
    for tname, tspec in spec.task_types.items():
        valid_identifier(tname, "任务类型名")
        require(tspec.name == tname, "TaskTypeSpec 名称与注册键不一致。", "INVALID_DATA")
        require(tspec.stages and tspec.initial_stage in tspec.stages,
                f"任务类型 {tname} 缺少有效的初始阶段。", "INVALID_DATA")
        require(isinstance(tspec.stage_aliases, dict), f"task_types.{tname}.stage_aliases 必须是对象。", "INVALID_DATA")
        for alias, target in tspec.stage_aliases.items():
            valid_identifier(alias, "阶段别名")
            require(alias not in CLOSED, f"阶段别名 {alias} 不能使用保留终态名。", "INVALID_DATA")
            require(alias not in tspec.stages, f"阶段别名 {alias} 不能与已定义阶段同名。", "INVALID_DATA")
            require(target in tspec.stages, f"阶段别名 {alias} 指向的目标阶段 {target} 未定义。", "INVALID_DATA")
        for sname, sspec in tspec.stages.items():
            valid_identifier(sname, "阶段名")
            require(sspec.name == sname, "StageSpec 名称与注册键不一致。", "INVALID_DATA")
            for target in (sspec.next or ()):
                require(target in tspec.stages, f"阶段 {sname} 的流转目标 {target} 未定义。", "INVALID_DATA")
            for g in sspec.enter_guards:
                get_guard(g, scope="enter")
            for p in sspec.enter_prepare:
                get_prepare(p)
        for g in tspec.create_guards:
            get_guard(g, scope="create")
        for g in tspec.complete_guards:
            get_guard(g, scope="complete")
        for p in tspec.create_prepare:
            get_prepare(p)
        missing_immut = []
        for g in spec.immutable_guards.get(tname, ()):
            allowed = _GUARD_SCOPES.get(g, frozenset())
            if allowed == {"create"}:
                if g not in tspec.create_guards:
                    missing_immut.append(g)
            elif allowed == {"complete"}:
                if g not in tspec.complete_guards:
                    missing_immut.append(g)
            elif g not in tspec.create_guards and g not in tspec.complete_guards:
                missing_immut.append(g)
        require(not missing_immut,
                f"不允许削弱 {spec.pack}/{tname} 的核心门禁：{', '.join(sorted(set(missing_immut)))}。",
                "INVALID_DATA")
        gcfg_root = tspec.guard_config
        require(isinstance(gcfg_root, dict), f"task_types.{tname}.guard_config 必须是对象。", "INVALID_DATA")
        for gname, gcfg in gcfg_root.items():
            gpath = f"task_types.{tname}.guard_config.{gname}"
            require(isinstance(gname, str) and bool(IDENTIFIER.fullmatch(gname)),
                    f"{gpath} 门禁名格式无效。", "INVALID_DATA")
            require(gname in _GUARDS, f"{gpath} 引用了未注册的门禁检查器。", "INVALID_DATA")
            require(gname in tspec.complete_guards, f"{gpath} 未在 complete_guards 中启用。", "INVALID_DATA")
            validator = _GUARD_CONFIG_VALIDATORS.get(gname)
            require(validator is not None, f"{gpath} 对应的门禁不支持参数配置。", "INVALID_DATA")
            require(isinstance(gcfg, dict), f"{gpath} 必须是对象。", "INVALID_DATA")
        base_tspec = base.task_types.get(tname) if base is not None else None
        for gname in tspec.complete_guards:
            validator = _GUARD_CONFIG_VALIDATORS.get(gname)
            if validator is not None:
                gpath = f"task_types.{tname}.guard_config.{gname}"
                merged_cfg = gcfg_root.get(gname)
                base_cfg = base_tspec.guard_config.get(gname) if base_tspec is not None else None
                validator(merged_cfg, base_cfg, path=gpath)
    require(isinstance(spec.autonomy, AutonomySpec) and spec.autonomy.mode in ("supervised", "closed-loop"),
            "Workflow autonomy 配置无效。", "INVALID_DATA")
    if spec.autonomy.mode == "closed-loop":
        require(isinstance(spec.autonomy.target_branch, str) and bool(spec.autonomy.target_branch),
                "autonomy.mode 为 closed-loop 时必须配置有效的 target_branch。", "INVALID_DATA")
        has_human_signoff = any("human_signoff" in guards for guards in spec.immutable_guards.values()) or any(
            tspec.has_guard("human_signoff") for tspec in spec.task_types.values()
        )
        require(not has_human_signoff,
                "包含 human_signoff 门禁的 Pack/Work 禁止启用 autonomy.mode=closed-loop。", "INVALID_DATA")
    for validator in _HOOKS["workflow_validator"]:
        validator(spec)
    return spec


def register_workflow(spec):
    validate_workflow_spec(spec)
    _WORKFLOWS[spec.pack] = spec
    return spec


def get_workflow(pack="coding"):
    ensure_extensions()
    if pack in _WORKFLOWS:
        return _WORKFLOWS[pack]
    from . import packs
    wf_path = core.ROOT / "packs" / pack / "workflow.json"
    if wf_path.exists() or wf_path.is_symlink():
        return packs.pack_workflow(pack)
    raise Error("INVALID_DATA", f"未注册的工作流 Pack：{pack}。")


def default_workflow():
    return get_workflow("coding")


def workflow_for(work=None):
    ensure_extensions()
    from . import packs
    return packs.resolve_workflow(work)


def task_type_for(task, work=None):
    wf = workflow_for(work)
    tname = task.get("type", wf.default_task_type)
    if tname in wf.task_types:
        return wf.task_types[tname]
    return wf.task_types[wf.default_task_type]


# --- 通用核心门禁检查器（领域无关、纯只读、零外部副作用） ---

def _guard_requires_resource(ctx):
    require(ctx["repos"], "正式任务需要至少一个仓库。")


def _guard_requires_explicit_acceptance(ctx):
    if ctx["args"].acceptance is None:
        require(ctx["spec"].default_acceptance is not None, "回测、调查和审查任务需要明确验收条件。")


def _guard_no_duplicate_active_title(ctx):
    doc = ctx["doc"]
    repos = ctx["repos"]
    for existing in ctx["store"].find("task", field="title", value=doc["title"]):
        require(existing["status"] in CLOSED or set(existing["repos"]) != set(repos),
                "存在同名活跃任务。", "CONFLICT", existing=brief(existing))


def _guard_no_blocker(ctx):
    if "gaps" in ctx:
        if ctx["doc"].get("blocker"):
            ctx["gaps"].append("blocked")
        return
    require(not ctx["doc"].get("blocker"), "任务存在未解除阻塞。", "INCOMPLETE")


def _guard_confirmed_plan(ctx):
    """enter_guards 与 complete_guards 共用：核验任务已关联至少一个已确认方案/大纲（Plan）。"""
    if "gaps" in ctx:
        from . import evidence
        evidence.check_confirmed_plan_guard(ctx)
        return
    store = ctx["store"]
    doc = ctx["doc"]
    for ref in doc.get("links", []):
        if "@" in ref:
            continue
        try:
            linked = store.get(ref)
        except Exception:
            continue
        if linked.get("kind") == "plan" and linked.get("status") == "confirmed":
            from .records import plan_repos_compatible
            if plan_repos_compatible(linked.get("repos"), doc.get("repos")):
                return
    require(False, "进入当前阶段或结案前须先关联并确认方案/大纲（Plan）。", "INCOMPLETE")


def _guard_artifact_digest(ctx):
    from . import evidence
    evidence.check_artifact_digest_guard(ctx)


def _guard_checklist_pass(ctx):
    from . import evidence
    evidence.check_cases_guard(ctx, require_cases=True)


def _guard_metric_pass(ctx):
    from . import evidence
    spec = ctx["spec"]
    evidence.check_cases_guard(ctx, require_cases=True, replay=(spec.has_guard("metric_pass") and not spec.has_guard("git_gate")))


def _guard_human_signoff(ctx):
    ctx["state"]["require_signoff"] = True


def _guard_conclusion(ctx):
    if not ctx["doc"].get("conclusion"):
        ctx["gaps"].append("missing_conclusion")


# --- 通用核心准备器（事务内纯派生字段固化，零外部 I/O 副作用） ---

def _prepare_init_task_defaults(ctx):
    a = ctx["args"]
    doc = ctx["doc"]
    risks = sorted(set(getattr(a, "risk", None) or ()))
    doc["level"] = "standard" if risks else (getattr(a, "level", None) or "light")
    doc["risk_factors"] = risks


def _prepare_apply_acceptance(ctx):
    a = ctx["args"]
    doc = ctx["doc"]
    spec = ctx["spec"]
    if a.acceptance is None:
        doc["acceptance"] = spec.default_acceptance
        doc["default_acceptance"] = True
    else:
        doc["acceptance"] = text(a.acceptance, 2048)


def _prepare_pin_artifact_digest(ctx):
    art_snap = getattr(ctx["args"], "_artifact_snapshot", None)
    if art_snap is None:
        return
    doc = ctx["doc"]
    old_digest = doc.get("artifact_digest")
    doc["artifacts"] = list(art_snap["artifacts"])
    doc["artifact_digest"] = art_snap["digest"]
    doc["artifact_files"] = list(art_snap["files"])
    if doc.get("candidate") != art_snap["digest"] or old_digest != art_snap["digest"]:
        doc["candidate"] = art_snap["digest"]
        doc["acceptance_rev"] += 1
    ctx["artifact_pinned"] = True


def _init_core_builtins():
    for name, fn, scopes in (
        ("requires_resource", _guard_requires_resource, ("create",)),
        ("requires_explicit_acceptance", _guard_requires_explicit_acceptance, ("create",)),
        ("no_duplicate_active_title", _guard_no_duplicate_active_title, ("create",)),
        ("no_blocker", _guard_no_blocker, ("enter", "complete")),
        ("confirmed_plan", _guard_confirmed_plan, ("enter", "complete")),
        ("checklist_pass", _guard_checklist_pass, ("complete",)),
        ("metric_pass", _guard_metric_pass, ("complete",)),
        ("artifact_digest", _guard_artifact_digest, ("complete",)),
        ("human_signoff", _guard_human_signoff, ("complete",)),
        ("conclusion", _guard_conclusion, ("complete",)),
    ):
        register_guard(name, fn, scopes=scopes)

    for name, fn in (
        ("init_task_defaults", _prepare_init_task_defaults),
        ("apply_acceptance", _prepare_apply_acceptance),
        ("pin_artifact_digest", _prepare_pin_artifact_digest),
    ):
        register_prepare(name, fn)


_init_core_builtins()
