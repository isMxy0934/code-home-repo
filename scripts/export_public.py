#!/usr/bin/env python3
"""按严格白名单将通用框架导出到公开仓库，执行写前隐私词强阻断扫描并保留公开仓独有文件。"""
import argparse
from contextlib import ExitStack
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
WHITELIST = (
    "AGENTS.md",
    "README.md",
    "wf",
    "wf-mcp",
    ".agents",
    "docs",
    "examples",
    "packs",
    "scripts",
    "site",
    "tests",
)
PUBLIC_PACKS = ("coding", "general")
EXCLUDED_PATHS = (
    Path("docs/architecture-v6.md"),
)
IGNORED_NAMES = {"__pycache__", ".DS_Store"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}


def _is_excluded(rel: Path) -> bool:
    if rel.parts and rel.parts[0] == "packs" and len(rel.parts) >= 2 and rel.parts[1] not in PUBLIC_PACKS:
        return True
    return any(rel == ex or rel.is_relative_to(ex) for ex in EXCLUDED_PATHS)


PUBLIC_LOCAL_IGNORE = "/.local/\n"
PUBLIC_WORK_IGNORE = (
    "\n# 私人与业务 Work 数据（公开框架仓永不追踪，各自挂载私有仓或本地维护）\n"
    "/work/*\n"
    "!/work/.gitkeep\n"
)
BUILTIN_DENY_RULES = (
    ("builtin:private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("builtin:macos_user_path", re.compile(r"/" + r"Users/[A-Za-z0-9._-]+/")),
    ("builtin:linux_user_path", re.compile(r"/" + r"home/[A-Za-z0-9._-]+/")),
    ("builtin:windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\")),
    ("builtin:aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("builtin:github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("builtin:openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}\b")),
)


def _gitignore_entries(text):
    return {line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")}


def _validate_ref(ref):
    if (
        not isinstance(ref, str)
        or not ref
        or ref.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ref)
    ):
        raise ValueError(f"无效的 Git ref：{ref!r}")
    return ref


def _extract_git_ref(src_root, ref, tmp_root):
    """校验源仓库 ref（commit/tag）并通过 git archive 安全提取到隔离临时目录。"""
    ref = _validate_ref(ref)
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    rev = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(src_root), "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True, text=True, env=env,
    )
    if rev.returncode != 0:
        detail = (rev.stderr or rev.stdout or "").strip() or f"exit={rev.returncode}"
        raise ValueError(f"源仓库中找不到有效的 Git ref（{ref}）：{detail}")
    source_commit = rev.stdout.strip()

    arc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(src_root), "archive", "--format=tar", source_commit],
        capture_output=True, env=env,
    )
    if arc.returncode != 0:
        detail = (arc.stderr or b"").decode("utf-8", errors="replace").strip() or f"exit={arc.returncode}"
        raise ValueError(f"无法归档源仓库提交 {source_commit}：{detail}")

    tmp_root = Path(tmp_root).resolve()
    with tarfile.open(fileobj=io.BytesIO(arc.stdout), mode="r:") as tar:
        for member in tar.getmembers():
            raw_name = member.name.rstrip("/")
            if not raw_name or raw_name == ".":
                continue
            posix = PurePosixPath(raw_name)
            if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
                raise ValueError(f"归档包含不安全路径：{member.name}")
            rel = Path(*posix.parts)
            cur = tmp_root
            for part in rel.parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    raise ValueError(f"归档路径穿越软链接目录：{member.name}")
            dest = tmp_root / rel
            if dest.is_symlink():
                raise ValueError(f"归档包含冲突的软链接路径：{member.name}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ValueError(f"无法读取归档文件：{member.name}")
                with extracted, dest.open("wb") as out:
                    shutil.copyfileobj(extracted, out)
                os.chmod(dest, 0o755 if (member.mode & 0o111) else 0o644)
            elif member.issym():
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(member.linkname, dest)
            else:
                raise ValueError(f"不支持的归档条目类型：{member.name}")
    return source_commit


def load_deny_rules(deny_files, inline_rules, *, default_deny_file=None, use_default_deny=True):
    raw_lines = []
    effective_files = []
    seen_paths = set()
    if use_default_deny and default_deny_file is not None:
        df = Path(default_deny_file)
        if df.is_file() and not df.is_symlink():
            resolved = df.resolve()
            seen_paths.add(resolved)
            effective_files.append(resolved)
    for file_path in (deny_files or ()):
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"禁用词清单不存在：{path}")
        if path not in seen_paths:
            seen_paths.add(path)
            effective_files.append(path)
    for path in effective_files:
        raw_lines.extend(path.read_text(encoding="utf-8").splitlines())
    raw_lines.extend(inline_rules or [])
    rules = list(BUILTIN_DENY_RULES)
    for line in raw_lines:
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item.startswith("re:"):
            expr = item[3:].strip()
            if not expr:
                continue
            rules.append((item, re.compile(expr, re.IGNORECASE)))
        else:
            rules.append((item, re.compile(re.escape(item), re.IGNORECASE)))
    return rules


def iter_whitelisted_files(src_root):
    files = []
    for entry_name in WHITELIST:
        rel_entry = Path(entry_name)
        cur = src_root
        for part in rel_entry.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"白名单条目不得为软链接：{cur.relative_to(src_root)}")
        src = src_root / rel_entry
        if not src.exists():
            continue
        if _is_excluded(rel_entry):
            continue
        if src.is_file():
            files.append((rel_entry, src))
            continue
        for cur_dir, dirnames, filenames in os.walk(src, followlinks=False):
            cur_path = Path(cur_dir)
            kept_dirs = []
            for d in sorted(dirnames):
                if d in IGNORED_NAMES:
                    continue
                dpath = cur_path / d
                rel_d = dpath.relative_to(src_root)
                if _is_excluded(rel_d):
                    continue
                if dpath.is_symlink():
                    raise ValueError(f"白名单目录内禁止软链接：{rel_d}")
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                if fname in IGNORED_NAMES or Path(fname).suffix in IGNORED_SUFFIXES:
                    continue
                fpath = cur_path / fname
                rel_f = fpath.relative_to(src_root)
                if _is_excluded(rel_f):
                    continue
                if fpath.is_symlink():
                    raise ValueError(f"白名单目录内禁止软链接：{rel_f}")
                files.append((rel_f, fpath))
    return files


def scan_files(file_pairs, rules):
    if not rules:
        return []
    hits = []
    for rel, fpath in file_pairs:
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            raise ValueError(f"无法读取源文件 {rel}：{exc}") from exc
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pattern in rules:
                if pattern.search(line):
                    hits.append(f"{rel.as_posix()}:{lineno}: 命中禁用规则 {label!r}")
                    if len(hits) >= 50:
                        return hits
    return hits


def check_target_git_hygiene(dst_root):
    if not (dst_root / ".git").exists():
        return None, []
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    try:
        p = subprocess.run(
            ["git", "-C", str(dst_root), "ls-files", "work", ".local", "tmp"],
            capture_output=True, text=True, env=env,
        )
    except OSError as exc:
        return f"无法执行 git ls-files（fail-closed 阻断）：{exc}", []
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or "").strip() or f"exit={p.returncode}"
        return f"git ls-files 失败（fail-closed 阻断）：{detail}", []
    bad = [line.strip() for line in p.stdout.splitlines() if line.strip() and line.strip() != "work/.gitkeep"]
    return None, bad


def export_repo(src_root, dst_root, *, deny_files=(), deny_rules=(), dry_run=False, run_check=False, ref=None, use_default_deny=True):
    src_root = Path(src_root).resolve()
    dst_root = Path(dst_root).resolve()
    if src_root == dst_root:
        raise ValueError("目标目录不能与源仓库目录相同。")
    if dst_root.is_relative_to(src_root) or src_root.is_relative_to(dst_root):
        raise ValueError("目标目录与源仓库目录不能互相嵌套。")

    rules = load_deny_rules(
        deny_files, deny_rules,
        default_deny_file=src_root / ".local/export-deny.txt",
        use_default_deny=use_default_deny,
    )

    with ExitStack() as stack:
        effective_src = src_root
        source_commit = None
        if ref is not None:
            tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="export-public-ref-"))
            effective_src = Path(tmp_dir)
            source_commit = _extract_git_ref(src_root, ref, effective_src)

        file_pairs = iter_whitelisted_files(effective_src)
        if not file_pairs:
            raise ValueError("白名单内未找到可导出的框架文件。")

        gi_dst = dst_root / ".gitignore"
        src_gi = effective_src / ".gitignore"
        if src_gi.is_symlink():
            raise ValueError("源仓库 .gitignore 不得为软链接。")
        scan_pairs = list(file_pairs)
        if not gi_dst.exists() and not gi_dst.is_symlink() and src_gi.is_file():
            scan_pairs.append((Path(".gitignore"), src_gi))

        hits = scan_files(scan_pairs, rules)
        if hits:
            return 2, {"ok": False, "error": "DENY_MATCH", "hits": hits}

        git_err, bad_tracked = check_target_git_hygiene(dst_root)
        if git_err:
            return 2, {"ok": False, "error": "TARGET_GIT_CHECK_FAILED", "message": git_err}
        if bad_tracked:
            return 2, {"ok": False, "error": "PRIVATE_TRACKED_IN_TARGET", "files": bad_tracked}

        if gi_dst.is_symlink():
            raise ValueError("目标仓库 .gitignore 不得为软链接。")
        if gi_dst.is_file():
            gi_entries = _gitignore_entries(gi_dst.read_text(encoding="utf-8"))
            if not ({"/work/*", "work/*"} & gi_entries):
                return 2, {"ok": False, "error": "MISSING_WORK_IGNORE", "message": "目标仓 .gitignore 缺少 /work/* 忽略规则。"}
            if not ({"/.local/", "/.local", ".local/", ".local"} & gi_entries):
                return 2, {"ok": False, "error": "MISSING_LOCAL_IGNORE", "message": "目标仓 .gitignore 缺少 /.local/ 忽略规则。"}

        for entry_name in (*WHITELIST, ".gitignore", "work", "work/.gitkeep"):
            target_path = dst_root / entry_name
            if target_path.is_symlink():
                raise ValueError(f"目标目录路径不得为软链接：{entry_name}")

        ref_meta = {"source_ref": ref, "source_commit": source_commit} if ref is not None else {}

        if dry_run:
            return 0, {
                "ok": True,
                "dry_run": True,
                "files": len(file_pairs),
                "packs": sorted(PUBLIC_PACKS),
                "rules_checked": len(rules),
                **ref_meta,
            }

        dst_root.mkdir(parents=True, exist_ok=True)
        for entry_name in WHITELIST:
            src = effective_src / entry_name
            dst = dst_root / entry_name
            if not src.exists():
                continue
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
        for ex in EXCLUDED_PATHS:
            stale = dst_root / ex
            if stale.is_dir() and not stale.is_symlink():
                shutil.rmtree(stale)
            elif stale.exists() or stale.is_symlink():
                stale.unlink()
        for rel, fpath in file_pairs:
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fpath, dst)

        if not gi_dst.exists() and (effective_src / ".gitignore").is_file():
            base_gi = (effective_src / ".gitignore").read_text(encoding="utf-8").rstrip()
            base_entries = _gitignore_entries(base_gi)
            parts = [base_gi]
            if not ({"/.local/", "/.local", ".local/", ".local"} & base_entries):
                parts.append("\n# 本机运行态\n" + PUBLIC_LOCAL_IGNORE.rstrip())
            if not ({"/work/*", "work/*"} & base_entries):
                parts.append(PUBLIC_WORK_IGNORE.rstrip())
            gi_dst.write_text("\n".join(parts) + "\n", encoding="utf-8")

        (dst_root / "work").mkdir(exist_ok=True)
        gitkeep = dst_root / "work/.gitkeep"
        if not gitkeep.exists():
            gitkeep.write_text("", encoding="utf-8")

    check_summary = None
    if run_check:
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        p = subprocess.run(["bash", "scripts/check.sh"], cwd=dst_root, capture_output=True, text=True, env=env)
        if p.returncode != 0:
            return 4, {"ok": False, "error": "CHECK_FAILED", "stdout": p.stdout[-1500:], "stderr": p.stderr[-1500:], **ref_meta}
        check_summary = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else "OK"

    return 0, {
        "ok": True,
        "dry_run": False,
        "target": str(dst_root),
        "files": len(file_pairs),
        "packs": sorted(PUBLIC_PACKS),
        "rules_checked": len(rules),
        "check": check_summary,
        **ref_meta,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="公开仓库目标目录")
    parser.add_argument("--source", default=str(ROOT), help="源 Home Repo 根目录（默认当前仓库）")
    parser.add_argument("--ref", default=None, help="源仓库指定 Git ref/tag（如 v6.4.0），经 git archive 隔离精确导出")
    parser.add_argument("--deny-file", action="append", default=[], help="私有禁用词清单文件（每行一词，支持 re: 正则，# 为注释；始终与默认 .local/export-deny.txt 合并）")
    parser.add_argument("--no-default-deny", action="store_true", help="跳过默认 .local/export-deny.txt（仍执行内置隐私规则）")
    parser.add_argument("--deny", action="append", default=[], help="附加单条禁用词或 re: 正则")
    parser.add_argument("--dry-run", action="store_true", help="仅预扫白名单与禁用词，不写入目标目录")
    parser.add_argument("--check", action="store_true", help="导出后在目标目录执行 ./scripts/check.sh")
    args = parser.parse_args(argv)
    try:
        code, report = export_repo(
            args.source, args.target,
            deny_files=args.deny_file, deny_rules=args.deny,
            dry_run=args.dry_run, run_check=args.check, ref=args.ref,
            use_default_deny=not args.no_default_deny,
        )
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    import json
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
