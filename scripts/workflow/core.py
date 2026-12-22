"""通用的输入、路径、文件和并发保护。"""
import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = {"task": "tasks", "issue": "issues", "plan": "plans", "case": "cases",
           "suite": "suites", "verify": "summaries", "idea": "ideas", "feedback": "feedback"}
CLOSED = {"done", "cancelled", "archived", "resolved", "retired", "dropped"}
RESERVED = {"tmp", "scripts", "env", "config", "verify", "ideas", "plans", "issues", "feedback", "archive",
            "tasks", "cases", "summaries", "suites", "cross-repo"}


class Error(Exception):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def require(condition, message, code="INVALID_INPUT", **details):
    if not condition:
        raise Error(code, message, **details)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def slug(name):
    require(isinstance(name, str) and name not in RESERVED
            and re.fullmatch("[a-z][a-z0-9]*(-[a-z0-9]+)*", name) and len(name) <= 64,
            "Work 需要唯一的小写英文短名，可使用数字和连字符。")
    return name


def safe(path):
    require(path.is_relative_to(ROOT) and path.resolve() == path and not path.is_symlink(),
            "禁止路径越界或软链接。", "UNSAFE_PATH")
    if path.is_file():
        require(path.stat().st_nlink == 1, "拒绝多重硬链接。", "UNSAFE_PATH")
    return path


def read(path):
    require(safe(path).is_file(), "文件不可用。", "UNAVAILABLE")
    return path.read_text(encoding="utf-8")


@contextmanager
def locked():
    # 锁定 Home Repo 目录，不创建锁文件。先锁再解析上下文、检查版本和发布。
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def publish(path, content, before=None):
    parent = safe(path.parent)
    parent.mkdir(parents=True, exist_ok=True)
    safe(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=parent, encoding="utf-8", delete=False) as f:
            temp = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if before is None:
            require(not safe(path).exists(), "文件已存在。", "CONFLICT")
        else:
            require(read(path) == before, "源文件已变化，请重新读取。", "CONFLICT")
        os.replace(temp, path)
        temp = None
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)


def expected(actual, wanted):
    require(wanted is not None and wanted == actual, "请使用当前修订号 --rev 重试。",
            "CONFLICT", current_rev=actual)


def text(value, limit=256):
    require(isinstance(value, str) and value.strip() and len(value) <= limit and "\0" not in value,
            "缺少文本，或内容长度超出限制。")
    return value.strip()


def fields(data, allowed, *, example=None):
    extra = sorted(set(data) - set(allowed)) if isinstance(data, dict) else []
    if not isinstance(data, dict) or extra:
        details = {}
        if example is not None:
            details["allowed"] = sorted(allowed)
            details["example"] = example
        msg = "标准输入必须是 JSON 对象。" if not isinstance(data, dict) else f"存在未允许的字段：{', '.join(extra)}。"
        raise Error("INVALID_INPUT", msg, **details)


def lines(values, limit=256):
    require(isinstance(values, list) and len(values) <= 100, "需要不超过 100 项的列表。")
    return list(dict.fromkeys(text(v, limit) for v in values))


def without_private(doc):
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def brief(doc):
    keys = ("id", "kind", "title", "repos", "rev", "status", "updated", "version", "ref", "priority", "level", "risk_factors")
    return {k: doc[k] for k in keys if k in doc}
