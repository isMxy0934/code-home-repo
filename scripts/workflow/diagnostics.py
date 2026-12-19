"""只输出白名单字段。编译器、测试工具和服务的原始输出不会进入工作记录。"""
import os
import re
import selectors
import subprocess

from .core import ROOT

# 优先级由上到下。匹配到的任意原文都不能作为错误提示返回。
REASONS = (
    ("WORKTREE_PROTECTED", "工作树含需保留的文件，请先核对并迁走。", r"工作树包含需保留的文件|非普通 Finder 文件"),
    ("WORKTREE_DIRTY", "请先提交工作树中的改动再运行门禁。", r"工作树不干净"),
    ("WORKTREE_MISSING", "找不到唯一的独立工作树，请核对路径或分支。", r"找不到唯一的独立工作树|Repo missing at"),
    ("WORKTREE_UNSAFE", "无法确认工作树完整状态，已保留。", r"不能完整检查工作树状态|无法读取工作树清单"),
    ("REMOTE_FAILED", "无法确认最新远端基线，请检查远端连接和分支差异。", r"无法查询 origin|无法更新远端分支|包含最新远端提交"),
    ("PORT_IN_USE", "端口已被占用，请核对当前服务归属。", r"端口 \d+ (?:已被|进程归属不符)|EADDRINUSE|Address already in use"),
    ("OWNER_MISMATCH", "环境归属或代码版本不匹配，请核对原工作树。", r"归属记录|指定原工作树|启动期间版本或进程"),
    ("SERVICE_NOT_READY", "服务启动失败或未就绪，请检查本机依赖。", r"启动失败|未就绪|未停止"),
    ("GATE_STALE", "测试记录缺失或版本已变化，请重新执行门禁。", r"缺少有效测试结果|测试期间代码版本"),
    ("SCOPE_INCOMPLETE", "测试范围不完整，请核对变更模块并扩大测试范围。", r"测试范围遗漏|全量集成测试|跑全量|单测覆盖整个模块"),
    ("NO_TESTS", "没有取得完整的有效测试计数。", r"未检测到实际通过|缺少有效的测试文件|没有本次成功用例|未上报|没有上报|阶段不完整"),
    ("COMPILE_FAILED", "编译或类型检查失败。", r"COMPILATION ERROR|error TS\d+|\.java:\[\d+,\d+\]"),
    ("TEST_FAILED", "测试失败，请检查失败用例。", r"<<< (?:FAILURE|ERROR)|Tests run:.*(?:Failures|Errors): [1-9]|报告含失败|^not ok \d+"),
    ("REVIEW_CONFLICT", "部分会话已变化，请重新获取复盘队列。", r"部分版本已变化|会话.*变化|复盘.*失败"),
    ("MISSING_DEPENDENCY", "缺少可执行文件或运行依赖。", r"command not found|No such file or directory|not found in"),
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


def explain(output):
    data = re.sub(r"\x1b\[[0-9;]*m", "", output)
    reason, message = "TOOL_FAILED", "工具执行失败，未识别到可安全返回的诊断信息。"
    for code, hint, pattern in REASONS:
        if re.search(pattern, data, re.M):
            reason, message = code, hint
            break
    details = {"reason": reason}
    if reason == "WORKTREE_PROTECTED":
        found = re.search(r"(?:需保留的文件|Finder 文件) ['\"]([^'\"\n]+)['\"]", data)
        if found and (path := safe_file(found[1])):
            details["file"] = path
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


def invoke(command, env, kind):
    """并行排空两路管道。只保留短尾部，服务主进程退出后不等后台子进程关闭管道。"""
    tails = {name: bytearray() for name in ("stdout", "stderr")}
    with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc, selectors.DefaultSelector() as sel:
        for name in tails:
            sel.register(getattr(proc, name), selectors.EVENT_READ, name)
        while sel.get_map():
            for key, _ in sel.select(timeout=0.1):
                chunk = os.read(key.fd, 32768)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                buf = tails[key.data]
                buf.extend(chunk)
                if key.data == "stderr" or kind in ("env", "gate"):
                    del buf[:-65536]
            if kind == "env" and proc.poll() is not None:
                # 只读取此刻已经排队的余量，避免长期驻留的子进程不断写入。
                for key in list(sel.get_map().values()):
                    os.set_blocking(key.fd, False)
                    try:
                        tails[key.data].extend(os.read(key.fd, 65536))
                    except BlockingIOError:
                        pass
                break
        code = proc.wait()
    stdout, stderr = (buf.decode("utf-8", "replace").strip() for buf in tails.values())
    return code, stdout, stderr
