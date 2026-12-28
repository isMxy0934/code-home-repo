"""Coding 专属构建、测试与工作树日志白名单诊断解析器。"""
import re

CODING_REASONS = (
    ("DEFAULT_BRANCH_PROTECTED", "禁止通过 gate push 推送至默认分支。", r"禁止通过 gate push 推送至默认分支"),
    ("PUSH_TARGET_PREFIX_FORBIDDEN", "跨分支推送仅允许配置的 quickDeployPrefix 前缀，请核对目标分支或 branchPolicy.quickDeployPrefix。", r"跨分支推送仅允许 .+ 前缀"),
    ("PUSH_TARGET_INVALID_FORMAT", "目标分支不符合 quickDeployPrefix 命名规范（需使用小写字母、数字和连字符组成的 kebab-case）。", r"目标分支 .+ 不符合 .+ 命名规范"),
    ("PUSH_TARGET_INVALID", "无效目标分支名，请提供合法的 Git 分支名称。", r"无效目标分支名"),
    ("PROTECTED_PATH", "变更命中受保护路径（autonomy.protected_paths），禁止 gate land。", r"变更命中受保护路径"),
    ("TARGET_BRANCH_MISSING", "远端跟踪分支不存在，无法执行 gate land。", r"远端跟踪分支 .* 不存在"),
    ("NON_FAST_FORWARD", "远端目标分支已前移（非快进），推送已被原子拒绝。", r"non-fast-forward|fetch first|\[rejected\]"),
    ("WORKTREE_PROTECTED", "工作树含需保留的文件，请先核对并迁走。", r"工作树包含需保留的文件|非普通 Finder 文件"),
    ("UNIT_ONLY_BLOCKED", "当前变更命中集成边界或任务不支持 --unit-only，请运行完整门禁。", r"命中集成边界|仅 light 级任务允许.*--unit-only|未配置 lightTestPhases"),
    ("GATE_PREFLIGHT", "门禁前置预检未通过，请先逐项清理工作树、分支或基线阻断后再重跑。", r"门禁前置预检未通过"),
    ("WORKTREE_DIRTY", "请先提交工作树中的改动再运行门禁。", r"工作树不干净"),
    ("WORKTREE_MISSING", "找不到唯一的独立工作树，请核对路径或分支。", r"找不到唯一的独立工作树|Repo missing at"),
    ("WORKTREE_UNSAFE", "无法确认工作树完整状态，已保留。", r"不能完整检查工作树状态|无法读取工作树清单"),
    ("GIT_FAILED", "底层 git 命令执行失败，请检查仓库配置、状态或权限。", r"git worktree list failed|fatal: unable to access|fatal: not a git repository"),
    ("REMOTE_FAILED", "无法确认最新远端基线，请检查远端连接和分支差异。", r"无法查询 origin|无法更新远端分支|包含最新远端提交"),
    ("PORT_IN_USE", "端口已被占用，请核对当前服务归属。", r"端口 \d+ (?:已被|进程归属不符)|EADDRINUSE|Address already in use"),
    ("OWNER_MISMATCH", "环境归属或代码版本不匹配，请核对原工作树。", r"归属记录|指定原工作树|启动期间版本或进程"),
    ("SERVICE_NOT_READY", "服务启动失败或未就绪，请检查本机依赖。", r"启动失败|未就绪|未停止"),
    ("GATE_STALE", "测试记录缺失或版本已变化，请重新执行门禁。", r"缺少有效测试结果|测试期间代码版本"),
    ("SCOPE_INCOMPLETE", "测试范围不完整，请核对变更模块并扩大测试范围。", r"测试范围遗漏|全量集成测试|跑全量|单测覆盖整个模块"),
    ("NO_TESTS", "没有取得完整的有效测试计数。", r"未检测到实际通过|缺少有效的测试文件|没有本次成功用例|未上报|没有上报|阶段不完整"),
    ("COMPILE_FAILED", "编译或类型检查失败。", r"COMPILATION ERROR|error TS\d+|\.java:\[\d+,\d+\]"),
    ("TEST_FAILED", "测试失败，请检查失败用例。", r"<<< (?:FAILURE|ERROR)|Tests run:.*(?:Failures|Errors): [1-9]|报告含失败|^not ok \d+"),
)


def safe_file(path):
    path = path.strip().removeprefix("./")
    if path.startswith("/"):
        path = path.rsplit("/", 1)[-1]
    if (re.fullmatch(r"[\w./ -]{1,160}", path) and ".." not in path.split("/")
            and not re.search(r"(?i)password|token|secret|credential|\.env|\.pem|\.key|[a-z0-9]{32}", path)):
        return path
    return None


SAFE_SCALAR = re.compile(r"^(?:true|false|null|none|undefined|-?\d+(?:\.\d+)?|[A-Z][A-Z0-9_]{1,31})$")


def safe_scalar(value):
    token = value.strip().strip("'\"<>`")
    return token if SAFE_SCALAR.fullmatch(token) else None


def safe_assertion(data):
    patterns = (
        r"expected:\s*<([^>\n]{1,40})>\s+but was:\s*<([^>\n]{1,40})>",
        r"expected\s+([^\s,\n]{1,40})\s+to\s+(?:equal|be)\s+([^\s,\n]{1,40})",
        r"expected:\s*([^\n]{1,40})\n\s*actual:\s*([^\n]{1,40})",
    )
    for pattern in patterns:
        match = re.search(pattern, data, re.I)
        if match:
            exp, act = safe_scalar(match[1]), safe_scalar(match[2])
            if exp and act:
                return dict(expected=exp, actual=act)
    return None


def explain_coding(data):
    reason, message = None, None
    for code, hint, pattern in CODING_REASONS:
        if re.search(pattern, data, re.M):
            reason, message = code, hint
            break
    if reason is None:
        return None
    details = {"reason": reason}
    if reason == "PUSH_TARGET_PREFIX_FORBIDDEN":
        m_pref = re.search(r"跨分支推送仅允许 ([^\s，]+) 前缀", data)
        if m_pref:
            raw_prefix = m_pref[1]
            if raw_prefix == "<未配置>":
                details["allowed_prefix"] = None
                message = "当前仓库未配置 branchPolicy.quickDeployPrefix，禁止跨分支推送；请推送至当前分支或先在仓库清单配置 quickDeployPrefix。"
            elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", raw_prefix) and safe_file(raw_prefix):
                details["allowed_prefix"] = raw_prefix
                message = f"跨分支推送仅允许 {raw_prefix} 前缀，请调整目标分支或核对 branchPolicy.quickDeployPrefix。"
    elif reason == "PUSH_TARGET_INVALID_FORMAT":
        m_fmt = re.search(r"不符合 ([^\s，]+)<kebab-case> 命名规范", data)
        if m_fmt:
            raw_prefix = m_fmt[1]
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", raw_prefix) and safe_file(raw_prefix):
                details["expected_format"] = f"{raw_prefix}<kebab-case>"
                message = f"目标分支不符合 {raw_prefix}<kebab-case> 命名规范（前缀后须为小写字母、数字和连字符组成的 kebab-case）。"
    elif reason == "WORKTREE_PROTECTED":
        found = re.search(r"(?:需保留的文件|Finder 文件) ['\"]([^'\"\n]+)['\"]", data)
        if found and (path := safe_file(found[1])):
            details["file"] = path
    elif reason == "WORKTREE_DIRTY":
        m_dirty = re.search(r"工作树不干净（\d+ 项：([^）\n]+)）", data)
        if m_dirty:
            files = [safe_file(p.removesuffix(" 等")) for p in m_dirty[1].split(", ")]
            clean = [f for f in files if f]
            if clean:
                details["dirty_files"] = clean
    elif reason == "GATE_PREFLIGHT":
        m_pre = re.search(r"门禁前置预检未通过（共 \d+ 项）：([^\n]+)", data)
        if m_pre:
            fixed_allow = (
                "请指定工作树根目录",
                "工作树与清单中的仓库不匹配",
                "origin 推送目标与清单不一致",
                "请使用本地分支",
            )
            items = []
            for part in m_pre[1].split("；"):
                part = part.strip()
                if part in fixed_allow:
                    items.append(part)
                elif part.startswith("工作树不干净"):
                    m_d = re.search(r"工作树不干净（(\d+) 项：([^）\n]+)）", part)
                    if m_d:
                        clean = [f for p in m_d[2].split(", ") if (f := safe_file(p.removesuffix(" 等")))]
                        items.append(
                            f"工作树不干净（{m_d[1]} 项：{', '.join(clean)}）" if clean
                            else f"工作树不干净（{m_d[1]} 项）"
                        )
                    else:
                        items.append("工作树不干净")
                elif part.startswith("缺少本地测试脚本："):
                    name = safe_file(part.partition("：")[2])
                    items.append(f"缺少本地测试脚本：{name}" if name else "缺少本地测试脚本")
            if items:
                details["preflight_issues"] = items[:6]
    elif reason == "PORT_IN_USE":
        match = re.search(r"(?:端口 |EADDRINUSE[^\n]*:)(\d{1,5})\b", data)
        if match and 0 < int(match[1]) <= 65535:
            details["port"] = int(match[1])
    elif reason == "COMPILE_FAILED":
        match = re.search(r"(?<![\w./-])([\w./-]{1,400}\.(?:tsx?|jsx?|java))[:(]+\[?(\d{1,7})[,:](\d{1,6})", data)
        if match and (path := safe_file(match[1])):
            details.update(file=path, line=int(match[2]), column=int(match[3]))
        if match := re.search(r"\berror (TS\d{3,6})\b", data):
            details["compiler_code"] = match[1]
    elif reason == "TEST_FAILED":
        names = re.findall(r"\b([A-Za-z_][\w$]{0,90}(?:Test|Tests|IT))(?:[.#][\w$]+)?(?=[: (.\n]|$)", data)
        node_names = re.findall(r"^not ok \d+ - ([A-Za-z0-9_./ -]{1,80})$", data, re.M)
        combined = [n for n in names if safe_file(n)] + [n.strip() for n in node_names if safe_file(n)]
        details["tests"] = list(dict.fromkeys(combined))[:8]
        loc = re.search(r"(?<![\w./-])([\w./-]{1,200}\.(?:tsx?|jsx?|cjs|mjs|java)):(\d{1,7})(?::(\d{1,6}))?", data)
        if loc and (path := safe_file(loc[1])):
            details.update(file=path, line=int(loc[2]))
            if loc[3]:
                details["column"] = int(loc[3])
        if diff := safe_assertion(data):
            details["assertion"] = diff
    return message, details
