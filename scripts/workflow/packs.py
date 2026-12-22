"""声明式领域包（packs/）与工作空间 workflow.json 加载器，及两级按需 Skills 发现。"""
from copy import deepcopy
import json
from pathlib import Path
import re

from . import core, registry
from .core import Error, fields, require, safe

WORKFLOW_FIELDS = ("schema", "pack", "default_task_type", "entities", "immutable_guards", "task_types")
TASK_TYPE_FIELDS = (
    "initial_stage", "requires_resource", "default_acceptance",
    "create_guards", "create_prepare", "complete_guards", "guard_config", "stages", "stage_aliases",
)
STAGE_FIELDS = ("label", "human_gate", "allow_complete", "next", "enter_guards", "enter_prepare", "skills")
ALLOWED_ENTITIES = frozenset(("rules", "resource", "idea", "issue", "plan", "case", "task", "verify", "retro"))

_WF_CACHE = {}


def _str_tuple(raw, label, *, validate_id=True):
    if raw is None:
        return ()
    require(isinstance(raw, list) and all(isinstance(x, str) and x.strip() for x in raw),
            f"{label} 必须是非空字符串列表。", "INVALID_DATA")
    if validate_id:
        for item in raw:
            registry.valid_identifier(item, label)
    return tuple(dict.fromkeys(raw))


def _bool_field(obj, key, default=False):
    val = obj.get(key, default)
    require(isinstance(val, bool), f"{key} 必须是布尔值。", "INVALID_DATA")
    return val


def _build_policy(name, complete_guards, create_prepare):
    provided = registry.resolve_policy(name, complete_guards, create_prepare)
    if provided is not None:
        return provided
    gset = set(complete_guards)

    def _reqs(task, work=None):
        items = []
        if "code_review" in gset:
            items.append("code_review")
        if "confirmed_plan" in gset:
            items.append("confirmed_plan")
        if "artifact_digest" in gset:
            items.append("artifact_digest")
        if "checklist_pass" in gset or "metric_pass" in gset:
            items.extend(["case", "verify"])
        if "human_signoff" in gset:
            items.append("review_digest")
        if "conclusion" in gset:
            items.append("conclusion")
        return items

    def _reasons(task, work=None):
        parts = []
        if "code_review" in gset:
            parts.append("需完成代码审查")
        if "confirmed_plan" in gset:
            parts.append("需已确认方案/大纲")
        if "artifact_digest" in gset:
            parts.append("需锁定交付产物快照")
        if "checklist_pass" in gset or "metric_pass" in gset:
            parts.append("需通过质检用例核验")
        if "human_signoff" in gset:
            parts.append("需人工签收")
        if "conclusion" in gset:
            parts.append("需填写收尾结论")
        return [f"{name} 任务：" + ("，".join(parts) if parts else "无额外结案门禁") + "。"]

    return _reqs, _reasons


def _parse_stages(raw_stages, tname):
    require(isinstance(raw_stages, dict) and raw_stages, f"task_types.{tname} 缺少 stages。", "INVALID_DATA")
    stages = {}
    for sname, scfg in raw_stages.items():
        registry.valid_identifier(sname, "阶段名")
        require(isinstance(scfg, dict), f"stages.{sname} 必须是对象。", "INVALID_DATA")
        fields(scfg, STAGE_FIELDS)
        label = scfg.get("label", sname)
        require(isinstance(label, str) and len(label) <= 64 and "\0" not in label,
                f"stages.{sname}.label 无效。", "INVALID_DATA")
        stages[sname] = registry.StageSpec(
            name=sname,
            label=label,
            next=_str_tuple(scfg.get("next", []), f"stages.{sname}.next"),
            human_gate=_bool_field(scfg, "human_gate", False),
            allow_complete=_bool_field(scfg, "allow_complete", False),
            enter_guards=_str_tuple(scfg.get("enter_guards", []), f"stages.{sname}.enter_guards"),
            enter_prepare=_str_tuple(scfg.get("enter_prepare", []), f"stages.{sname}.enter_prepare"),
            skills=_str_tuple(scfg.get("skills", []), f"stages.{sname}.skills"),
        )
    return stages


def _merge_dict_tree(base_map, override_map):
    """递归合并嵌套对象，始终返回新副本，绝不原地修改共享 Pack 配置。"""
    merged = deepcopy(base_map) if isinstance(base_map, dict) else {}
    for k, v in override_map.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _merge_dict_tree(merged[k], v)
        else:
            merged[k] = deepcopy(v)
    return merged


def _parse_task_type(tname, tcfg, *, base_spec=None):
    registry.valid_identifier(tname, "任务类型名")
    require(isinstance(tcfg, dict), f"task_types.{tname} 必须是对象。", "INVALID_DATA")
    fields(tcfg, TASK_TYPE_FIELDS)

    if "stages" in tcfg:
        stages = _parse_stages(tcfg["stages"], tname)
    elif base_spec is not None:
        stages = dict(base_spec.stages)
    else:
        raise Error("INVALID_DATA", f"task_types.{tname} 缺少 stages。")

    if "stage_aliases" in tcfg:
        raw_aliases = tcfg["stage_aliases"]
        require(isinstance(raw_aliases, dict), f"task_types.{tname}.stage_aliases 必须是对象。", "INVALID_DATA")
        stage_aliases = {
            registry.valid_identifier(k, "阶段别名"): registry.valid_identifier(v, "目标阶段名")
            for k, v in raw_aliases.items()
        }
    elif base_spec is not None:
        stage_aliases = {k: v for k, v in base_spec.stage_aliases.items() if v in stages and k not in stages}
    else:
        stage_aliases = {}

    if "initial_stage" in tcfg:
        initial_stage = registry.valid_identifier(tcfg.get("initial_stage"), f"task_types.{tname}.initial_stage")
    elif base_spec is not None:
        initial_stage = base_spec.initial_stage
    else:
        raise Error("INVALID_DATA", f"task_types.{tname} 缺少 initial_stage。")

    requires_resource = (
        _bool_field(tcfg, "requires_resource", True)
        if "requires_resource" in tcfg or base_spec is None
        else base_spec.requires_resource
    )
    create_guards = (
        _str_tuple(tcfg.get("create_guards", []), f"task_types.{tname}.create_guards")
        if "create_guards" in tcfg or base_spec is None
        else base_spec.create_guards
    )
    create_prepare = (
        _str_tuple(tcfg.get("create_prepare", []), f"task_types.{tname}.create_prepare")
        if "create_prepare" in tcfg or base_spec is None
        else base_spec.create_prepare
    )
    complete_guards = (
        _str_tuple(tcfg.get("complete_guards", []), f"task_types.{tname}.complete_guards")
        if "complete_guards" in tcfg or base_spec is None
        else base_spec.complete_guards
    )
    base_gcfg = (
        {k: deepcopy(v) for k, v in base_spec.guard_config.items() if k in complete_guards}
        if base_spec is not None else {}
    )
    if "guard_config" in tcfg:
        raw_gcfg = tcfg.get("guard_config")
        require(isinstance(raw_gcfg, dict), f"task_types.{tname}.guard_config 必须是对象。", "INVALID_DATA")
        for gname, gval in raw_gcfg.items():
            require(isinstance(gval, dict), f"task_types.{tname}.guard_config.{gname} 必须是对象。", "INVALID_DATA")
        guard_config = _merge_dict_tree(base_gcfg, raw_gcfg)
    else:
        guard_config = base_gcfg
    if "default_acceptance" in tcfg:
        default_acc = tcfg.get("default_acceptance")
        if default_acc is not None:
            require(isinstance(default_acc, str) and default_acc.strip() and len(default_acc) <= 512,
                    f"task_types.{tname}.default_acceptance 无效。", "INVALID_DATA")
    else:
        default_acc = base_spec.default_acceptance if base_spec is not None else None

    req_fn, reason_fn = _build_policy(tname, complete_guards, create_prepare)
    return registry.TaskTypeSpec(
        name=tname,
        initial_stage=initial_stage,
        stages=stages,
        stage_aliases=stage_aliases,
        requires_resource=requires_resource,
        create_guards=create_guards,
        create_prepare=create_prepare,
        complete_guards=complete_guards,
        guard_config=guard_config,
        default_acceptance=default_acc,
        requirements_fn=req_fn,
        reasons_fn=reason_fn,
    )


def parse_workflow_dict(data, *, expected_pack=None, base=None):
    require(isinstance(data, dict), "workflow.json 顶层必须是 JSON 对象。", "INVALID_DATA")
    if "intents" in data:
        raise Error(
            "INVALID_DATA",
            "workflow.json 的 intents 字段已移除：请删除该字段，改用统一技能目录 skills（SKILL.md 头部描述）。",
        )
    fields(data, WORKFLOW_FIELDS)
    require(data.get("schema") == 1, "workflow.json 仅支持 schema=1。", "INVALID_DATA")

    if "pack" in data or base is None:
        pack = registry.valid_identifier(data.get("pack"), "Pack 名称")
    else:
        pack = base.pack
    if expected_pack is not None:
        require(pack == expected_pack, f"workflow.json 的 pack ({pack}) 与预期 ({expected_pack}) 不一致。", "INVALID_DATA")

    if "entities" in data or base is None:
        entities = _str_tuple(data.get("entities"), "entities")
        require(entities and set(entities) <= ALLOWED_ENTITIES, "entities 包含不支持的原语。", "INVALID_DATA")
    else:
        entities = base.entities

    raw_immut = data.get("immutable_guards", {})
    require(isinstance(raw_immut, dict), "immutable_guards 必须是对象。", "INVALID_DATA")
    immutable_guards = dict(base.immutable_guards) if base is not None else {}
    for k, v in raw_immut.items():
        tkey = registry.valid_identifier(k, "任务类型名")
        extra = _str_tuple(v, f"immutable_guards.{k}")
        immutable_guards[tkey] = tuple(sorted(set(immutable_guards.get(tkey, ())) | set(extra)))

    if base is None:
        raw_types = data.get("task_types")
        require(isinstance(raw_types, dict) and raw_types, "workflow.json 缺少 task_types 定义。", "INVALID_DATA")
        task_types = {tname: _parse_task_type(tname, tcfg) for tname, tcfg in raw_types.items()}
    else:
        task_types = dict(base.task_types)
        if "task_types" in data:
            raw_types = data["task_types"]
            require(isinstance(raw_types, dict), "workflow.json 的 task_types 必须是对象。", "INVALID_DATA")
            for tname, tcfg in raw_types.items():
                registry.valid_identifier(tname, "任务类型名")
                if tcfg is None:
                    task_types.pop(tname, None)
                else:
                    task_types[tname] = _parse_task_type(tname, tcfg, base_spec=task_types.get(tname))

    if "default_task_type" in data or base is None:
        default_task_type = registry.valid_identifier(data.get("default_task_type"), "default_task_type")
    else:
        default_task_type = base.default_task_type

    spec = registry.WorkflowSpec(
        pack=pack,
        default_task_type=default_task_type,
        entities=entities,
        task_types=task_types,
        immutable_guards=immutable_guards,
    )
    return registry.validate_workflow_spec(spec, base=base)


def _safe_under(root_p, rel_path):
    """基于已解析的 root_p 逐层校验无软链接且不越界。"""
    p = root_p / rel_path
    cur = root_p
    for part in Path(rel_path).parts:
        cur = cur / part
        require(not cur.is_symlink(), "禁止路径越界或软链接。", "UNSAFE_PATH")
    require(p.resolve() == p and p.resolve().is_relative_to(root_p), "禁止路径越界或软链接。", "UNSAFE_PATH")
    require(p.is_file(), f"受管文件不可用或不是普通文件：{rel_path}", "INVALID_DATA")
    require(p.stat().st_nlink == 1, "禁止硬链接。", "UNSAFE_PATH")
    return p


def _spec_cache_token(spec):
    if spec is None:
        return None
    return (
        spec.pack,
        spec.default_task_type,
        spec.entities,
        tuple(sorted(spec.immutable_guards.items())),
        tuple(
            (
                tname, tspec.initial_stage, tspec.requires_resource, tspec.default_acceptance,
                tspec.create_guards, tspec.create_prepare, tspec.complete_guards,
                json.dumps(tspec.guard_config, sort_keys=True, separators=(",", ":")),
                tuple(sorted(tspec.stage_aliases.items())),
                tuple(
                    (sname, s.label, s.next, s.human_gate, s.allow_complete, s.enter_guards, s.enter_prepare, s.skills)
                    for sname, s in sorted(tspec.stages.items())
                ),
            )
            for tname, tspec in sorted(spec.task_types.items())
        ),
    )


def load_workflow_file(path, *, expected_pack=None, root=None, base=None):
    root_raw = Path(core.ROOT if root is None else root)
    root_p = root_raw.resolve()
    p = Path(path)
    if root_p == core.ROOT.resolve():
        require(safe(p).is_file(), "workflow.json 不可用或不是普通文件。", "INVALID_DATA")
        checked = p
    else:
        if p.is_relative_to(root_p):
            rel = p.relative_to(root_p)
        elif p.is_relative_to(root_raw):
            rel = p.relative_to(root_raw)
        else:
            raise Error("UNSAFE_PATH", "禁止路径越界或软链接。")
        checked = _safe_under(root_p, rel)
    st = checked.stat()
    base_key = _spec_cache_token(base)
    cache_key = (str(checked), st.st_ino, st.st_mtime_ns, st.st_size, expected_pack, base_key)
    cached = _WF_CACHE.get(cache_key)
    if cached is not None:
        return cached
    raw = checked.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Error("INVALID_DATA", f"workflow.json 解析失败：{exc}") from None
    spec = parse_workflow_dict(data, expected_pack=expected_pack, base=base)
    if len(_WF_CACHE) > 64:
        _WF_CACHE.clear()
    _WF_CACHE[cache_key] = spec
    return spec


def pack_workflow(pack="coding", root=None):
    registry.ensure_extensions()
    pack = pack or "coding"
    registry.valid_identifier(pack, "Pack 名称")
    root_p = Path(core.ROOT if root is None else root).resolve()
    wf_path = root_p / "packs" / pack / "workflow.json"
    if wf_path.exists() or wf_path.is_symlink():
        return load_workflow_file(wf_path, expected_pack=pack, root=root_p)
    if pack in registry._WORKFLOWS:
        return registry._WORKFLOWS[pack]
    raise Error("INVALID_DATA", f"未注册的工作流 Pack：{pack}。")


def resolve_workflow(work=None, root=None):
    root_p = Path(core.ROOT if root is None else root).resolve()
    if not isinstance(work, dict):
        return pack_workflow("coding", root=root_p)
    pack = work.get("pack") or "coding"
    base = pack_workflow(pack, root=root_p)
    work_wf = root_p / "work" / work["name"] / "config/workflow.json"
    if not work_wf.exists() and not work_wf.is_symlink():
        return base
    return load_workflow_file(work_wf, expected_pack=pack, root=root_p, base=base)


def _skill_description(checked_path):
    """提取 SKILL.md frontmatter 中的精简 description，避免目录膨胀。"""
    try:
        raw = checked_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    head = re.match(r"^---\n(.*?)\n---(?:\n|$)", raw, re.S)
    if not head:
        return ""
    match = re.search(r"^description:[ \t]*(.*)$", head[1], re.M)
    if not match:
        return ""
    desc = match[1].strip().strip("\"'")
    for sep in ("。", "：", "；"):
        idx = desc.find(sep)
        if 10 <= idx <= 52:
            desc = desc[:idx]
            break
    if len(desc) > 160:
        desc = desc[:157].rstrip() + "..."
    return desc


def resolve_skill_path(skill_name, work=None, root=None):
    """按 Work 专属 -> Pack 专属 -> 公共 .agents/skills 优先级解析 SKILL.md 相对路径与简述。"""
    root_p = Path(core.ROOT if root is None else root).resolve()
    candidates = []
    if isinstance(work, dict):
        pack = work.get("pack") or "coding"
        if work.get("name"):
            candidates.append((f"work/{work['name']}/skills/{skill_name}/SKILL.md", "work"))
        candidates.append((f"packs/{pack}/skills/{skill_name}/SKILL.md", "pack"))
    candidates.append((f".agents/skills/{skill_name}/SKILL.md", "core"))
    for rel, scope in candidates:
        cur = root_p
        for part in Path(rel).parts[:-1]:
            cur = cur / part
            require(not cur.is_symlink(), "禁止路径越界或软链接。", "UNSAFE_PATH")
        full = root_p / rel
        if full.exists() or full.is_symlink():
            checked = _safe_under(root_p, rel)
            return dict(name=skill_name, description=_skill_description(checked), scope=scope, path=rel)
    return None


def discover_work_skills(work, root=None):
    """列出当前 Work 可用的全部能力目录（core -> pack -> work 同名覆盖），统一校验防软/硬链接。"""
    root_p = Path(core.ROOT if root is None else root).resolve()
    pack = (work.get("pack") or "coding") if isinstance(work, dict) else "coding"
    roots = [
        ("core", root_p / ".agents/skills"),
        ("pack", root_p / "packs" / pack / "skills"),
    ]
    if isinstance(work, dict) and work.get("name"):
        roots.append(("work", root_p / "work" / work["name"] / "skills"))
    seen = {}
    for scope, base in roots:
        if base.is_symlink():
            raise Error("UNSAFE_PATH", "禁止路径越界或软链接。")
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.name.startswith("."):
                continue
            skill_md = entry / "SKILL.md"
            if entry.is_symlink() or skill_md.is_symlink():
                raise Error("UNSAFE_PATH", "禁止路径越界或软链接。")
            if not entry.is_dir() or not skill_md.exists():
                continue
            rel = skill_md.relative_to(root_p).as_posix()
            checked = _safe_under(root_p, rel)
            seen[entry.name] = dict(name=entry.name, description=_skill_description(checked), scope=scope, path=rel)
    return [seen[k] for k in sorted(seen)]


def stage_skills_detail(work, task_type, stage, root=None):
    wf = resolve_workflow(work, root=root)
    names = wf.stage_skills(task_type, stage)
    resolved, missing = [], []
    for name in names:
        hit = resolve_skill_path(name, work, root=root)
        if hit:
            resolved.append(hit)
        else:
            missing.append(name)
    return resolved, missing


def stage_skills_for(work, task_type, stage, root=None):
    resolved, _ = stage_skills_detail(work, task_type, stage, root=root)
    return resolved


def rules_template(pack, work_name, resources, root=None):
    pack = pack or "coding"
    root_p = Path(core.ROOT if root is None else root).resolve()
    tpl_rel = f"packs/{pack}/rules.template.md"
    tpl = root_p / tpl_rel
    if resources:
        lines = []
        for r in resources:
            role = "主力开发仓" if r["mode"] == "active" else "只读参考仓"
            if r.get("kind", "git") == "git":
                lines.append(f"- `{r['name']}`（别名 `{r['alias']}`，{role}，{r.get('stack', 'Unknown')}）：补充该仓的接口兼容性、测试与改动红线。")
            else:
                lines.append(f"- `{r['alias']}`（`{r['mode']}` / `{r.get('kind')}`）：{r.get('path', '')}")
    else:
        lines = ["- 当前工作空间为无代码仓模式（`repos: []`），按本规则与 `workflow.json` 推进交付。"]
    if tpl.exists() or tpl.is_symlink():
        checked = _safe_under(root_p, tpl_rel)
        return (checked.read_text(encoding="utf-8")
                .replace("{work}", work_name)
                .replace("{resource_lines}", "\n".join(lines)))
    return (
        f"# {work_name} 工作空间专属规则\n\n"
        f"> 本文件仅作用于 `work/{work_name}/`，可通过 `./wf --work {work_name} work rules` 查看。\n\n"
        f"## 资源与权限边界\n\n" + "\n".join(lines) + "\n\n"
        f"## 工作约束\n\n"
        f"- 方案、大纲或关键交付须经人工确认后再推进下一阶段。\n"
        f"- 仅保存脱敏验收摘要，不复制敏感凭证或大体积原始日志。\n"
    )
