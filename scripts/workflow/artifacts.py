"""非代码产物的锁外 SHA-256 快照计算与防篡改校验。仅接受显式文件清单，禁止软链接与递归盲扫目录。"""
import hashlib
import os
from pathlib import Path
import stat

from .core import ROOT, Error, encode, require, safe

MAX_ARTIFACTS = 32
CHUNK_SIZE = 1024 * 1024


def _assert_no_symlink_chain(base, raw_target, canon):
    """在解引用之前逐层校验中间目录与目标文件均非软链接，且最终路径严格落在 base 内。"""
    cur = base
    for part in raw_target.relative_to(base).parts:
        cur = cur / part
        require(not cur.is_symlink(), f"产物路径不得包含软链接：{canon}。", "UNSAFE_PATH")
    resolved = raw_target.resolve()
    require(resolved == raw_target and resolved.is_relative_to(base),
            f"产物路径越界或含软链接：{canon}。", "UNSAFE_PATH")
    return resolved


def _resolve_artifact_file(work, resources, raw_path):
    require(isinstance(raw_path, str) and raw_path.strip() and "\0" not in raw_path and len(raw_path) <= 512,
            "产物文件路径无效。")
    rel = raw_path.strip()
    p = Path(rel)
    require(not p.is_absolute() and ".." not in p.parts, "产物路径必须是工作空间或活跃资源内的相对路径。", "UNSAFE_PATH")

    work_dir = safe(ROOT / "work" / work["name"])
    # 允许两种显式相对形式：
    # 1. <resource_alias>:<rel_path>（前缀精确匹配已注册资源别名，避免误伤含冒号的本地文件名）
    # 2. 相对于 work/<Work>/ 的文件路径（如 drafts/ep01.md、drafts/ep01:cut.md）
    res = None
    sub = ""
    if ":" in rel:
        alias, _, sub = rel.partition(":")
        if alias and "/" not in alias and "\\" not in alias:
            res = next((r for r in resources if r["alias"] == alias), None)

    if res is not None:
        sub_p = Path(sub)
        require(sub and not sub_p.is_absolute() and ".." not in sub_p.parts,
                "资源产物路径格式须为 <alias>:<relative-path>。", "UNSAFE_PATH")
        require(res["mode"] == "active", f"只读资源 {res['alias']} 不能作为交付产物来源。", "READ_ONLY")
        base_raw = Path(res["path"])
        require(not base_raw.is_symlink(), f"资源目录不得为软链接：{res['alias']}。", "UNSAFE_PATH")
        base = base_raw.resolve()
        canon = f"{res['alias']}:{sub_p.as_posix()}"
        raw_target = base / sub_p
    else:
        base = work_dir
        canon = p.as_posix()
        raw_target = work_dir / p

    target = _assert_no_symlink_chain(base, raw_target, canon)
    return canon, target


def _sha256_file(path):
    """单次打开文件句柄并通过 fstat 原子采集元数据与 SHA-256，消除 stat/open 间 TOCTOU。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        h = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=True) as f:
            fd = None
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest(), st
    finally:
        if fd is not None:
            os.close(fd)


def _overall_digest(files):
    canonical = [dict(path=f["path"], size=f["size"], sha256=f["sha256"]) for f in files]
    return "art-" + hashlib.sha256(encode(canonical).encode()).hexdigest()[:16]


def probe_key(task):
    return (task["id"], task.get("artifact_digest"), tuple(task.get("artifacts") or ()))


def hash_artifacts(work, resources, raw_paths):
    """在文件锁外计算显式产物文件清单的确定性 SHA-256 摘要。"""
    require(isinstance(raw_paths, list) and 0 < len(raw_paths) <= MAX_ARTIFACTS,
            f"产物清单需包含 1~{MAX_ARTIFACTS} 个显式文件。")
    resolved = {}
    for item in raw_paths:
        try:
            canon, target = _resolve_artifact_file(work, resources, item)
        except Error:
            raise
        except OSError as exc:
            raise Error("UNAVAILABLE", f"产物文件无法访问：{item}（{exc}）。") from None
        resolved[canon] = target

    files = []
    for canon in sorted(resolved):
        target = resolved[canon]
        try:
            sha, st = _sha256_file(target)
        except (FileNotFoundError, IsADirectoryError):
            raise Error("NOT_FOUND", f"产物文件不存在或不是普通文件：{canon}。") from None
        except OSError as exc:
            raise Error("UNAVAILABLE", f"产物文件无法读取：{canon}（{exc}）。") from None
        require(stat.S_ISREG(st.st_mode), f"产物文件不存在或不是普通文件：{canon}。", "NOT_FOUND")
        require(st.st_nlink == 1, f"拒绝多重硬链接产物文件：{canon}。", "UNSAFE_PATH")
        files.append(dict(path=canon, size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=sha))
    overall = _overall_digest(files)
    return dict(digest=overall, artifacts=[f["path"] for f in files], files=files)


def verify_artifacts(work, resources, task, *, fast=False):
    """锁外重算已锁定产物的当前磁盘快照，检测缺失、无权限、软链接替换或内容篡改。

    - fast=False（task check / task complete）：强制全量 SHA-256 重算（单次 open + fstat）。
    - fast=True（task context 高频只读）：先核对 size 与 mtime_ns，仅变化或缺失元数据时重算 SHA-256。
    """
    pinned_paths = task.get("artifacts") or []
    pinned_digest = task.get("artifact_digest")
    key = probe_key(task)
    if not pinned_paths:
        return dict(ok=False, missing=[], changed=False, digest=None, _probe_key=key)
    pinned_meta = {
        f["path"]: f for f in (task.get("artifact_files") or [])
        if isinstance(f, dict) and isinstance(f.get("path"), str)
    }
    missing = []
    files = []
    for item in sorted(pinned_paths):
        canon = item
        try:
            canon, target = _resolve_artifact_file(work, resources, item)
            if fast:
                st = target.stat()
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    missing.append(canon)
                    continue
                meta = pinned_meta.get(canon)
                if (meta is not None
                        and meta.get("size") == st.st_size
                        and meta.get("mtime_ns") == st.st_mtime_ns
                        and isinstance(meta.get("sha256"), str)):
                    sha = meta["sha256"]
                else:
                    sha, st = _sha256_file(target)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        missing.append(canon)
                        continue
            else:
                sha, st = _sha256_file(target)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    missing.append(canon)
                    continue
        except (Error, OSError):
            missing.append(canon)
            continue
        files.append(dict(path=canon, size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=sha))
    if missing:
        return dict(ok=False, missing=missing, changed=False, digest=None, _probe_key=key)
    current = _overall_digest(files)
    changed = pinned_digest is not None and current != pinned_digest
    return dict(ok=not changed and bool(pinned_digest), missing=[], changed=changed,
                digest=current, files=files, _probe_key=key)
