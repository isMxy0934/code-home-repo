"""通用子进程执行与白名单错误诊断分发器（领域专属解析器通过 register_explainer 挂载）。"""
import os
import re
import selectors
import subprocess

from . import registry
from .core import ROOT

CORE_REASONS = (
    ("REVIEW_CONFLICT", "部分会话已变化，请重新获取复盘队列。", r"部分版本已变化|会话.*变化|复盘.*失败"),
    ("UNSAFE_PATH", "本地日志路径包含软链接或非法硬链接。", r"禁止软链接路径|禁止非普通文件或硬链接"),
    ("MISSING_DEPENDENCY", "缺少可执行文件或运行依赖。", r"command not found|No such file or directory|not found in"),
)

_EXPLAINERS = []

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@'\":]+(?::[^\s/@'\"]*)?@"), r"\1[REDACTED]@"),
    (re.compile(r"/(?:Users|home)/[^/\s'\":]+/"), "~/"),
)


def sanitize_stderr(raw, limit=400):
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    cleaned = re.sub(r"\x1b\[[0-9;]*m", "", raw or "")
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def register_explainer(fn):
    _EXPLAINERS.append(fn)
    return fn


def explain(output):
    registry.ensure_extensions()
    data = re.sub(r"\x1b\[[0-9;]*m", "", output)
    for explainer in _EXPLAINERS:
        hit = explainer(data)
        if hit is not None:
            return hit
    for code, hint, pattern in CORE_REASONS:
        if re.search(pattern, data, re.M):
            return hint, {"reason": code}
    return "工具执行失败，未识别到可安全返回的诊断信息。", {"reason": "TOOL_FAILED"}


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
