#!/usr/bin/env python3
"""显式按需安装或更新 packs/<pack>/vendor-skills.json 声明的第三方开源 Skill 到 .local/vendor-skills/。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from project import ROOT, remote_id
import vendor_skills as vs

GIT_SAFE_CONFIG = (
    "-c", "core.symlinks=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "protocol.file.allow=never",
    "-c", "protocol.ext.allow=never",
    "-c", "submodule.recurse=false",
    "-c", "core.fsmonitor=false",
)


def _git_env():
    return dict(os.environ, GIT_TERMINAL_PROMPT="0")


def _run_git(args, *, cwd=None):
    return subprocess.run(
        ["git", *GIT_SAFE_CONFIG, *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def _resolve_pack(root, *, pack=None, work=None):
    has_pack = pack is not None
    has_work = work is not None
    if has_pack == has_work:
        raise ValueError("必须且只能指定 --pack 或 --work 其中之一。")
    if has_pack:
        if not vs.valid_id(pack):
            raise ValueError(f"Pack 名称无效：{pack}")
        return pack
    if not vs.valid_id(work):
        raise ValueError(f"Work 名称无效：{work}")
    wjson = Path(root).resolve() / "work" / work / "config/work.json"
    if wjson.is_symlink() or not wjson.is_file() or wjson.resolve() != wjson:
        raise ValueError(f"找不到工作空间配置：work/{work}/config/work.json")
    data = json.loads(wjson.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"work/{work}/config/work.json 格式无效")
    resolved = data["pack"] if "pack" in data else "coding"
    if not vs.valid_id(resolved):
        raise ValueError(f"work/{work}/config/work.json 中的 pack 无效：{resolved}")
    return resolved


def _rm_path(path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _is_independent_git_dir(repo_dir):
    git_dir = Path(repo_dir) / ".git"
    return not git_dir.is_symlink() and git_dir.is_dir() and git_dir.resolve() == git_dir


def _head_sha(repo_dir, runner=_run_git):
    if not _is_independent_git_dir(repo_dir):
        return None
    p = runner(["-C", str(repo_dir), "rev-parse", "--short", "HEAD"])
    return p.stdout.strip() if p.returncode == 0 else None


def _clone_commands(entry, dest_dir):
    subpaths = entry.get("subpaths")
    if subpaths:
        return [
            ["clone", "--depth", "1", "--filter=blob:none", "--sparse", "--", entry["repo"], str(dest_dir)],
            ["-C", str(dest_dir), "sparse-checkout", "set", "--cone", "--", *subpaths],
        ]
    return [["clone", "--depth", "1", "--", entry["repo"], str(dest_dir)]]


def sync_entry(root, entry, *, dry_run=False, update=False, runner=_run_git):
    root_p = Path(root).resolve()
    sym_err = vs.check_chain_no_symlink(root_p, entry["path"])
    if sym_err:
        raise ValueError(sym_err)
    vendor_dir = root_p / vs.VENDOR_ROOT_REL
    target = root_p / entry["path"]
    if target.exists() and not target.is_dir():
        raise ValueError(f"目标路径不是目录：{entry['path']}")

    if target.exists():
        if not update:
            check = vs.check_installed(root_p, entry)
            if check["status"] != "installed":
                raise ValueError(f"{entry['id']} 现有目录异常（{check['reason']}），请先清理或加 --update 收敛后重试")
            return dict(id=entry["id"], action="skipped", path=entry["path"],
                        commit=_head_sha(target, runner=runner), skill_count=check["skill_count"])
        if not _is_independent_git_dir(target):
            raise ValueError(f"{entry['id']} 不是有效的独立 Git 仓库目录，无法 --update")
        if target.resolve() != target or not target.resolve().is_relative_to(vendor_dir):
            raise ValueError(f"{entry['id']} 目录路径越界，拒绝 --update")
        st = runner(["-C", str(target), "status", "--porcelain"])
        if st.returncode != 0 or st.stdout.strip():
            raise ValueError(f"{entry['id']} 工作区不干净或状态检查失败，拒绝 --update")
        rem = runner(["-C", str(target), "remote", "get-url", "origin"])
        if rem.returncode != 0 or remote_id(rem.stdout.strip()) != remote_id(entry["repo"]):
            raise ValueError(f"{entry['id']} 的 origin 与清单 repo 不一致，拒绝 --update")
        before_sha = _head_sha(target, runner=runner)
        # 先 ff-only 拉取最新提交，再按最新 subpaths 刷新 cone（支持全量↔子集双向安全收敛迁移）
        cmds = [["-C", str(target), "pull", "--ff-only"]]
        if entry.get("subpaths"):
            cmds.append(["-C", str(target), "sparse-checkout", "set", "--cone", "--", *entry["subpaths"]])
        elif (target / ".git/info/sparse-checkout").exists():
            cmds.append(["-C", str(target), "sparse-checkout", "disable"])
        if dry_run:
            return dict(id=entry["id"], action="would_update", path=entry["path"],
                        before_commit=before_sha, commands=[["git", *GIT_SAFE_CONFIG, *c] for c in cmds])
        for cmd in cmds:
            res = runner(cmd)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise RuntimeError(f"更新 {entry['id']} 失败：{detail}")
        check_after = vs.check_installed(root_p, entry)
        if check_after["status"] != "installed":
            raise RuntimeError(f"更新后校验 {entry['id']} 失败：{check_after['reason']}")
        return dict(id=entry["id"], action="updated", path=entry["path"],
                    before_commit=before_sha, commit=_head_sha(target, runner=runner),
                    skill_count=check_after["skill_count"])

    if dry_run:
        cmds = _clone_commands(entry, target)
        return dict(id=entry["id"], action="would_install", path=entry["path"],
                    commands=[["git", *GIT_SAFE_CONFIG, *c] for c in cmds])

    vendor_dir.mkdir(parents=True, exist_ok=True)
    tmp_name = f".tmp-{entry['id']}-{os.getpid()}"
    tmp_dir = vendor_dir / tmp_name
    _rm_path(tmp_dir)
    try:
        for cmd in _clone_commands(entry, tmp_dir):
            res = runner(cmd)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise RuntimeError(f"拉取 {entry['id']} 失败：{detail}")
        tmp_entry = dict(entry, path=(vs.VENDOR_ROOT_REL / tmp_name).as_posix())
        check = vs.check_installed(root_p, tmp_entry)
        if check["status"] != "installed":
            raise RuntimeError(f"拉取结果校验失败（{entry['id']}）：{check['reason']}")
        os.replace(tmp_dir, target)
    except BaseException:
        _rm_path(tmp_dir)
        raise
    return dict(id=entry["id"], action="installed", path=entry["path"],
                commit=_head_sha(target, runner=runner), skill_count=check["skill_count"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Home Repo 根目录")
    parser.add_argument("--pack", help="目标 Pack 名称（与 --work 互斥）")
    parser.add_argument("--work", help="目标 Work 名称（自动解析对应 Pack，与 --pack 互斥）")
    parser.add_argument("--only", action="append", default=[], help="仅安装/更新指定 id（可重复）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览将执行的 git 命令，不写盘")
    parser.add_argument("--update", action="store_true", help="显式更新已存在的目录（--ff-only 并刷新 subpaths）")
    args = parser.parse_args(argv)

    try:
        pack = _resolve_pack(args.root, pack=args.pack, work=args.work)
        pack_dir = Path(args.root).resolve() / "packs" / pack
        if pack_dir.is_symlink() or not pack_dir.is_dir() or pack_dir.resolve() != pack_dir:
            raise ValueError(f"找不到 Pack 目录：packs/{pack}")
        mf = vs.pack_manifest_path(args.root, pack)
        entries = vs.load_manifest(mf, args.root) if (mf.exists() or mf.is_symlink()) else []
        if args.only:
            by_id = {e["id"]: e for e in entries}
            unknown = [sid for sid in args.only if sid not in by_id]
            if unknown:
                raise ValueError(f"清单中不存在指定的第三方 Skill：{', '.join(unknown)}")
            selected = [by_id[sid] for sid in dict.fromkeys(args.only)]
        else:
            selected = entries
        results = [sync_entry(args.root, e, dry_run=args.dry_run, update=args.update) for e in selected]
    except (ValueError, RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, "pack": pack, "dry_run": args.dry_run, "items": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
