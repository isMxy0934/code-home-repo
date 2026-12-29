"""工作空间独立仓库清单与项目规则，选择仅在本次调用或当前进程环境中有效。"""
import fcntl
import hashlib
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from .core import FOLDERS, ROOT, Error, digest, expected, publish, read, require, safe, slug, now, text

MAX_WORK_REQUESTS = 64
_F_GETPATH = getattr(fcntl, "F_GETPATH", 50)
_DARWIN_DATA_VOLUME = Path("/System/Volumes/Data")


def _absolute(value):
    return isinstance(value, str) and "\0" not in value and Path(value).is_absolute()


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[\w][\w.-]*", value)


RESOURCE_KINDS = ("git", "dir")


def _manifest_entries(manifest):
    if not isinstance(manifest, dict):
        return None
    return manifest.get("resources") if "resources" in manifest else manifest.get("repos")


def catalog_index(manifest):
    """按资源/仓库名和别名建立唯一索引，向下兼容 repos.json 与泛化 resources.json。"""
    require(isinstance(manifest, dict) and all(_absolute(manifest[k]) for k in ("baseDir", "worktreeBaseDir") if k in manifest),
            "仓库清单格式无效，目录需使用绝对路径。", "INVALID_DATA")
    entries = _manifest_entries(manifest)
    require(isinstance(entries, list), "仓库清单格式无效，目录需使用绝对路径。", "INVALID_DATA")
    index = {}
    for entry in entries:
        kind = entry.get("kind", "git") if isinstance(entry, dict) else None
        require(isinstance(entry, dict) and _identifier(entry.get("alias")) and _identifier(entry.get("name"))
                and entry.get("mode") in ("active", "reference") and kind in RESOURCE_KINDS
                and _absolute(entry.get("path")),
                "仓库名称、别名、权限模式或绝对路径无效。", "INVALID_DATA")
        alias, name = entry["alias"], entry["name"]
        require(alias not in index and name not in index, "仓库名或别名冲突。", "INVALID_DATA")
        normalized = dict(entry, kind=kind, branchPolicy=entry.get("branchPolicy", manifest.get("branchPolicy", {})))
        index[alias] = index[name] = normalized
    return index


def _resolve_safe(value):
    if not _absolute(value):
        return None
    try:
        return Path(value).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


@contextmanager
def _work_locked(work_dir):
    checked = safe(work_dir)
    require(checked.is_dir(), f"Work 目录不存在：{work_dir.name}。", "NOT_FOUND")
    fd = os.open(checked, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield checked
    finally:
        os.close(fd)


def _canonical_dir(path):
    """返回目录的规范真实路径：在 macOS 上经 F_GETPATH 还原 APFS 真实大小写、Unicode 形态并折叠 firmlink。"""
    p = Path(path)
    if sys.platform == "darwin":
        fd = None
        try:
            fd = os.open(p, os.O_RDONLY)
            raw = fcntl.fcntl(fd, _F_GETPATH, bytes(1024))
            text_path = raw.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
            if text_path:
                cand = Path(text_path)
                if cand != _DARWIN_DATA_VOLUME and cand.is_relative_to(_DARWIN_DATA_VOLUME):
                    folded = Path("/") / cand.relative_to(_DARWIN_DATA_VOLUME)
                    try:
                        if os.path.samefile(folded, cand):
                            cand = folded
                    except OSError:
                        pass
                try:
                    if os.path.samefile(cand, p):
                        return cand
                except OSError:
                    pass
        except OSError:
            pass
        finally:
            if fd is not None:
                os.close(fd)
    return p


def _inode_chain(path):
    """返回已存在路径从自身到根的 (st_dev, st_ino) 链。"""
    chain, seen = [], set()
    cur = path
    while True:
        try:
            st = os.stat(cur)
        except OSError:
            break
        key = (st.st_dev, st.st_ino)
        if key in seen:
            break
        seen.add(key)
        chain.append(key)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return chain


def _dir_relation(candidate, target):
    """判定两目录关系：'same' | 'child'（candidate 在 target 内）| 'parent'（candidate 包含 target）| None。"""
    cand = _canonical_dir(Path(candidate))
    targ = _canonical_dir(Path(target))
    if cand == targ:
        return "same"
    if cand.is_relative_to(targ):
        return "child"
    if targ.is_relative_to(cand):
        return "parent"

    try:
        if os.path.samefile(cand, targ):
            return "same"
    except OSError:
        pass

    try:
        cand_st = os.stat(cand)
        cand_key = (cand_st.st_dev, cand_st.st_ino)
    except OSError:
        cand_key = None
    try:
        targ_st = os.stat(targ)
        targ_key = (targ_st.st_dev, targ_st.st_ino)
    except OSError:
        targ_key = None
    if cand_key is not None and targ_key is not None:
        if cand_key == targ_key:
            return "same"
        if targ_key in _inode_chain(cand)[1:]:
            return "child"
        if cand_key in _inode_chain(targ)[1:]:
            return "parent"

    if sys.platform == "darwin" and (cand == _DARWIN_DATA_VOLUME or _DARWIN_DATA_VOLUME.is_relative_to(cand)):
        if targ.is_absolute():
            probe = targ
            while True:
                data_mapped = _DARWIN_DATA_VOLUME / probe.relative_to(probe.anchor)
                try:
                    if os.path.samefile(data_mapped, probe):
                        return "parent"
                except OSError:
                    pass
                if probe.parent == probe:
                    break
                probe = probe.parent
    return None


def _next_work_resources(work_doc, alias, *, preserve_entries=None):
    """计算追加非 git 资源别名后的 work.json['resources']；仅当显式传入 preserve_entries 时保留旧版隐式可见目录。"""
    existing = work_doc.get("resources")
    if existing is not None:
        return list(existing) if alias in existing else [*existing, alias]
    if preserve_entries:
        implicit_dirs = [
            e["alias"] for e in preserve_entries
            if isinstance(e, dict) and e.get("kind", "git") != "git" and e.get("alias")
        ]
        return list(dict.fromkeys([*implicit_dirs, alias]))
    return [alias]


def _validate_real_dir(path_str):
    """校验目录路径：非空绝对路径、无 '..'、目标目录及其路径链均无软链接，并返回磁盘规范真实路径。"""
    raw_str = text(path_str, 1024)
    raw_path = Path(raw_str)
    require(raw_path.is_absolute(), f"目录资源路径必须是绝对路径：{raw_str}。")
    require(".." not in raw_path.parts, f"目录资源路径不得包含 '..' 路径段：{raw_str}。", "UNSAFE_PATH")
    check_path = raw_path
    # macOS 根目录下 /tmp、/var、/etc 为操作系统级符号链接（指向 private/*）；
    # 仅允许规范化该 OS 级根前缀，目标目录本身及其余所有路径段一律严禁软链接。
    if sys.platform == "darwin" and len(raw_path.parts) >= 3 and raw_path.parts[0] == "/":
        top = raw_path.parts[1]
        if top.lower() in ("tmp", "var", "etc"):
            top_p = Path("/") / top
            try:
                if top_p.is_symlink() and os.readlink(top_p) == f"private/{top.lower()}":
                    check_path = Path("/private", top.lower(), *raw_path.parts[2:])
            except OSError:
                pass
    cur = Path(check_path.anchor)
    for part in check_path.parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            raise Error("UNSAFE_PATH", f"目标目录或其路径链包含软链接：{raw_str}。")
        if not cur.exists():
            raise Error("NOT_FOUND", f"目标目录不存在：{raw_str}。")
    require(check_path.is_dir(), f"目标路径不是目录：{raw_str}。")
    try:
        resolved = check_path.resolve(strict=True)
    except OSError as exc:
        raise Error("UNAVAILABLE", f"目标目录无法解析：{raw_str}（{exc}）。") from None
    require(resolved == check_path, f"目标目录路径与真实路径不一致或包含软链接：{raw_str}。", "UNSAFE_PATH")
    return _canonical_dir(resolved)


def _parse_add_dir_spec(stripped_dir_path):
    if "=" in stripped_dir_path and not stripped_dir_path.startswith("/"):
        explicit_alias, _, path_str = stripped_dir_path.partition("=")
        explicit_alias = explicit_alias.strip()
        require(bool(_identifier(explicit_alias)), f"无效的资源别名：{explicit_alias}。")
    else:
        explicit_alias, path_str = None, stripped_dir_path
    resolved_dir = _validate_real_dir(path_str)
    return explicit_alias, resolved_dir


def _matches_repo(cwd, manifest, repos):
    # 损坏清单仍可凭有效的绝对路径识别归属，绝不能相对于调用目录解释路径。
    base = _resolve_safe(manifest.get("worktreeBaseDir"))
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        path, name = _resolve_safe(repo.get("path")), repo.get("name")
        is_git = repo.get("kind", "git") == "git"
        # 损坏清单中的名称也可能对应真实目录（如 .github），只允许单段路径用于拒绝误选。
        single_dir = isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name
        if (path and cwd.is_relative_to(path)) or (is_git and base and single_dir and cwd.is_relative_to(base / name)):
            return True
    return False


class Workspace:
    def __init__(self):
        self.works = {}
        self.manifests = {}
        self.catalogs = {}
        self.broken = {}
        self.pending = set()
        work_root = ROOT / "work"
        if not work_root.is_dir():
            return
        for folder in sorted(safe(work_root).iterdir()):
            if not folder.is_dir() or folder.name == "_personal":
                continue
            path = folder / "config/work.json"
            raw_name = folder.name
            if not path.exists() and not path.is_symlink():
                self.pending.add(raw_name)
                continue
            try:
                name = slug(raw_name)
                work = json.loads(read(path))
                require(isinstance(work, dict) and work.get("name") == name and work.get("schema") == 1 and
                        work.get("status") in ("active", "archived") and type(work.get("rev")) is int
                        and isinstance(work.get("repos"), list) and len(work["repos"]) == len(set(work["repos"]))
                        and ("resources" not in work or (isinstance(work["resources"], list)
                                                         and all(isinstance(x, str) for x in work["resources"])
                                                         and len(work["resources"]) == len(set(work["resources"]))))
                        and isinstance(work.get("env", {}), dict)
                        and ("pack" not in work or (isinstance(work["pack"], str)
                                                    and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", work["pack"]))),
                        "Work 清单无效。", "INVALID_DATA")
                self._index_manifest(name, required=bool(work["repos"] or work.get("resources")))
                for alias in work["repos"]:
                    entry = self.catalog_repo(name, alias)
                    require(entry["alias"] == alias and entry.get("kind", "git") == "git",
                            "Work 关联仓库需使用 git 仓库别名。", "INVALID_DATA")
                for alias in work.get("resources", []):
                    entry = self.catalog_repo(name, alias)
                    require(entry["alias"] == alias and entry.get("kind", "git") != "git",
                            "Work 关联目录资源需使用非 git 资源别名。", "INVALID_DATA")
                self.works[name] = work
            except (Error, OSError, ValueError, KeyError, TypeError) as exc:
                self.broken[raw_name] = str(exc)

    def _index_manifest(self, name, required):
        manifest = self._load_manifest(name, required)
        self.catalogs[name] = catalog_index(manifest)
        self.manifests[name] = manifest

    def _load_manifest(self, work_name, required=False):
        res_path = ROOT / "work" / work_name / "config/resources.json"
        repo_path = ROOT / "work" / work_name / "config/repos.json"
        path = res_path if safe(res_path).is_file() else repo_path
        if not safe(path).is_file():
            require(not required,
                    f"Work {work_name} 缺少独立仓库清单 work/{work_name}/config/repos.json（请按 V3.1 规范迁入该路径）。",
                    "REPO_NOT_FOUND")
            return {"repos": []}
        try:
            data = json.loads(read(path))
        except ValueError as exc:
            raise Error("INVALID_DATA", f"Work {work_name} 仓库清单 JSON 无效：{exc}")
        entries = _manifest_entries(data)
        require(isinstance(entries, list), "仓库清单格式无效。", "INVALID_DATA")
        return data

    def manifest(self, work_name):
        return self.manifests[work_name]

    def catalog_repo(self, work_name, key):
        entry = self.catalogs[work_name].get(key)
        require(entry is not None, "仓库未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
        return entry.copy()

    def repo(self, key, work):
        entry = self.catalog_repo(work["name"], key)
        require(entry["alias"] in work["repos"], "仓库未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
        return entry

    def repos(self, work):
        return [self.repo(a, work) for a in work["repos"]]

    def resource(self, key, work):
        entry = self.catalog_repo(work["name"], key)
        if work.get("resources") is not None:
            declared = set(work.get("repos", [])) | set(work["resources"])
            require(entry["alias"] in declared, "资源未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
        elif entry.get("kind", "git") == "git":
            require(entry["alias"] in work["repos"], "资源未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
        return entry

    def resources(self, work, kind=None):
        seen, items = set(), []
        explicit_res = work.get("resources")
        if explicit_res is not None:
            for alias in dict.fromkeys([*work.get("repos", []), *explicit_res]):
                entry = self.resource(alias, work)
                seen.add(entry["alias"])
                items.append(entry)
        else:
            for alias in work.get("repos", []):
                entry = self.repo(alias, work)
                seen.add(entry["alias"])
                items.append(entry)
            for entry in self.catalogs.get(work["name"], {}).values():
                if entry["alias"] in seen or entry.get("kind", "git") == "git":
                    continue
                seen.add(entry["alias"])
                items.append(entry.copy())
        return [item for item in items if kind is None or item.get("kind", "git") == kind]

    def rules(self, work):
        rel = f"work/{work['name']}/config/rules.md"
        path = ROOT / rel
        if not safe(path).is_file():
            return dict(work=work["name"], exists=False, path=rel, version=None, body="")
        body = read(path)
        return dict(work=work["name"], exists=True, path=rel,
                    version=hashlib.sha256(body.encode()).hexdigest()[:12], body=body)

    def pack_rules(self, work):
        pack = (work.get("pack") or "coding") if isinstance(work, dict) else "coding"
        rel = f"packs/{pack}/rules.md"
        pdir = ROOT / "packs" / pack
        if pdir.is_symlink():
            raise Error("UNSAFE_PATH", "禁止路径越界或软链接。")
        path = pdir / "rules.md"
        if not path.exists() and not path.is_symlink():
            return dict(pack=pack, exists=False, path=rel, version=None, body="")
        checked = safe(path)
        require(checked.is_file(), "领域规则必须是普通文件。", "INVALID_DATA")
        body = read(checked)
        return dict(pack=pack, exists=True, path=rel,
                    version=hashlib.sha256(body.encode()).hexdigest()[:12], body=body)

    def personal_rules(self):
        rel = "work/_personal/rules.md"
        pdir = ROOT / "work/_personal"
        if pdir.is_symlink():
            raise Error("UNSAFE_PATH", "禁止路径越界或软链接。")
        path = pdir / "rules.md"
        if not path.exists() and not path.is_symlink():
            return dict(exists=False, path=rel, version=None, body="")
        checked = safe(path)
        require(checked.is_file(), "个人规则必须是普通文件。", "INVALID_DATA")
        body = read(checked)
        return dict(exists=True, path=rel,
                    version=hashlib.sha256(body.encode()).hexdigest()[:12], body=body)

    def env_hints(self, work, repo):
        if repo.get("kind", "git") != "git":
            return []
        env_root = ROOT / "work" / work["name"] / "env"
        if not env_root.is_dir() or env_root.is_symlink():
            return []
        folder = env_root / repo["name"]
        if not folder.is_dir() or folder.is_symlink():
            return []
        hints = []
        cfg_dir = folder / "config"
        logs = cfg_dir / "logs.md"
        if cfg_dir.is_dir() and not cfg_dir.is_symlink() and logs.is_file() and not logs.is_symlink():
            hints.append(dict(source="logs", topic="logs"))
        vroot = folder / "verification"
        if vroot.is_dir() and not vroot.is_symlink():
            for p in sorted(vroot.glob("*/SKILL.md")):
                topic = p.parent.name
                if (topic not in ("logs", "index") and re.fullmatch(r"[a-z][a-z0-9-]*", topic)
                        and p.is_file() and not p.is_symlink() and not p.parent.is_symlink()):
                    hints.append(dict(source="verification", topic=topic))
        froot = folder / "features"
        if froot.is_dir() and not froot.is_symlink():
            for p in sorted(froot.glob("*.md")):
                if (p.name != "README.md" and p.stem not in ("logs", "index")
                        and re.fullmatch(r"[a-z][a-z0-9-]*", p.stem)
                        and p.is_file() and not p.is_symlink()):
                    hints.append(dict(source="feature", topic=p.stem))
        return hints

    def _has_repos(self, work, keys):
        registered = self.repos(work)
        return all(any(k in (r["alias"], r["name"]) for r in registered) for k in keys)

    def _has_resources(self, work, keys):
        registered = self.resources(work)
        return all(any(k in (r["alias"], r["name"]) for r in registered) for k in keys)

    def _matches_cwd(self, work, cwd):
        name = work["name"]
        return (cwd.is_relative_to(ROOT / "work" / name)
                or _matches_repo(cwd, self.manifest(name), self.resources(work)))

    def _check_cwd(self, cwd):
        root_resolved = ROOT.resolve()
        for name in sorted(self.broken.keys() | self.pending):
            reason = self.broken.get(name, "缺少 config/work.json")
            raw_folder = ROOT / "work" / name
            if cwd.is_relative_to(raw_folder):
                raise Error("INVALID_DATA", f"Work {name} 配置损坏：{reason}")
            folder = _resolve_safe(str(raw_folder))
            if folder and not root_resolved.is_relative_to(folder) and cwd.is_relative_to(folder):
                raise Error("INVALID_DATA", f"Work {name} 配置损坏：{reason}")
            try:
                manifest = self._load_manifest(name)
            except (Error, OSError, ValueError, TypeError):
                continue
            entries = _manifest_entries(manifest) or []
            if _matches_repo(cwd, manifest, entries):
                raise Error("INVALID_DATA", f"Work {name} 配置损坏：{reason}")

    def _reject_if_broken(self, name):
        sname = slug(name)
        if sname in self.broken:
            raise Error("INVALID_DATA", f"Work {sname} 配置损坏：{self.broken[sname]}")
        return sname

    def select(self, args):
        name = args.work
        if args.group == "work" and getattr(args, "name", None):
            require(not name or name == args.name, "两个 Work 参数不一致。")
            name = args.name
        if name:
            name = self._reject_if_broken(name)
        task = getattr(args, "task", None)
        if args.group == "task":
            task_id = getattr(args, "id", None)
            if isinstance(task_id, list):
                task_id = task_id[0] if len(task_id) == 1 else None
            if task_id is not None:
                task = task_id
        if (not name and task is None
                and not (args.group == "context"
                         and (getattr(args, "resource", None) is not None
                              or getattr(args, "topic", None) is not None))):
            task = os.getenv("WF_TASK")
        if task:
            require(re.fullmatch("TASK-[a-f0-9]{12}", task), "任务编号格式无效。")
            owners = [w for w in self.works if safe(ROOT / "work" / w / "tasks" / (task + ".md")).is_file()]
            if name:
                require(name in owners, "当前 Work 不包含此任务。", "NOT_FOUND")
            else:
                require(owners, "找不到任务。", "NOT_FOUND")
                require(len(owners) == 1, "任务归属有歧义。", "AMBIGUOUS", candidates=owners)
                name = owners[0]
        name = name or os.getenv("WF_WORK")
        if name:
            sname = self._reject_if_broken(name)
            require(sname in self.works, "找不到 Work。", "NOT_FOUND")
            return self.works[sname]

        cwd = Path.cwd().resolve()
        self._check_cwd(cwd)

        active = [w for w in self.works.values() if w["status"] == "active"]
        all_cwd = [w for w in self.works.values() if self._matches_cwd(w, cwd)]
        active_cwd = [w for w in all_cwd if w["status"] == "active"]
        repo = getattr(args, "repo", None)
        use_resources = args.group in ("resource", "context", "task", "plan", "case", "suite", "idea", "issue", "verify", "feedback", "search")
        if args.group == "context" and getattr(args, "resource", None):
            repo = args.resource
        if getattr(args, "alias", None) and args.alias != "cross-repo":
            repo = args.alias
            use_resources = False
        if (args.group in ("repo", "resource") and args.action == "resolve") or (
                args.group == "env" and args.action == "show" and args.key != "guide"):
            repo = args.key
            use_resources = args.group == "resource"
        keys = [repo] if isinstance(repo, str) else list(repo or [])

        # 若 cwd 明确属于已归档 Work（且不属任何活跃 Work），即使用户传了 --repo 也锁定该归档 Work，防止静默跨项目误写。
        if all_cwd and not active_cwd:
            candidates = all_cwd
        elif keys:
            pool = active_cwd if active_cwd else active
            matcher = self._has_resources if use_resources else self._has_repos
            matched = [w for w in pool if matcher(w, keys)]
            require(matched, "仓库未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
            candidates = matched
        elif active_cwd:
            candidates = active_cwd
        else:
            candidates = active
        if not candidates:
            raise Error("NOT_FOUND", "当前没有活跃的工作空间（Work）。请先运行 ./wf init <work-name> 或 ./wf demo 体验。")
        require(len(candidates) == 1, "请通过 --work 明确工作空间。", "AMBIGUOUS",
                candidates=[w["name"] for w in candidates])
        return candidates[0]

    def _has_existing_records(self, work_dir):
        for folder in FOLDERS.values():
            d = work_dir / folder
            if d.is_symlink():
                return folder
            if not d.exists():
                continue
            safe(d)
            if not d.is_dir():
                return folder
            for root_dir, dirnames, filenames in os.walk(d, followlinks=False):
                dirnames[:] = [dn for dn in dirnames if not dn.startswith(".")]
                for dn in dirnames:
                    if (Path(root_dir) / dn).is_symlink():
                        return folder
                if any(not fn.startswith(".") for fn in filenames):
                    return folder
        return None

    def change(self, args, work=None):
        if work is None:
            name = slug(args.name)
            require(not args.work or args.work == name, "两个 Work 参数不一致。")
            require(name not in self.works and name not in self.broken, "Work 已存在。", "CONFLICT")
            path = ROOT / "work" / name / "config/work.json"
            require(not safe(path).exists(), "Work 配置已存在。", "CONFLICT")
            work_dir = ROOT / "work" / name
            if work_dir.exists() or work_dir.is_symlink():
                safe(work_dir)
                existing_folder = self._has_existing_records(work_dir)
                if existing_folder:
                    raise Error("CONFLICT", f"目标目录已存在历史工作记录（work/{name}/{existing_folder}），请先核对或走恢复流程。")
            self._index_manifest(name, required=bool(args.repo))
            aliases = []
            for key in args.repo or ():
                entry = self.catalog_repo(name, key)
                require(entry.get("kind", "git") == "git", "只有 git 类型资源可关联为 Work 代码仓库。")
                if entry["alias"] not in aliases:
                    aliases.append(entry["alias"])
            work = dict(name=name, schema=1, rev=1, status="active", repos=aliases, created=now())
            before = None
        else:
            path = ROOT / "work" / work["name"] / "config/work.json"
            before = read(path)
            require(json.loads(before) == work, "Work 已发生变化。", "CONFLICT")
            expected(work["rev"], args.rev)
            if args.group == "repo":
                require(work["status"] == "active", "已归档的 Work 只读。", "READ_ONLY")
                entry = self.catalog_repo(work["name"], args.key)
                require(entry.get("kind", "git") == "git", "只有 git 类型资源可注册为代码仓库。")
                alias = entry["alias"]
                if alias in work["repos"]:
                    return work
                work = dict(work, repos=work["repos"] + [alias])
            elif args.group == "resource":
                require(work["status"] == "active", "已归档的 Work 只读。", "READ_ONLY")
                entry = self.catalog_repo(work["name"], args.key)
                alias = entry["alias"]
                if entry.get("kind", "git") == "git":
                    if alias in work["repos"]:
                        return work
                    work = dict(work, repos=work["repos"] + [alias])
                else:
                    existing = work.get("resources")
                    if existing is not None and alias in existing:
                        return work
                    # resource register 必须遵守单条显式授权契约（不静默批量授权清单内其他未登记目录）。
                    work = dict(work, resources=_next_work_resources(work, alias))
            else:
                work = dict(work, status="archived" if args.action == "archive" else "active")
            work.update(rev=work["rev"] + 1, updated=now())
        if not args.dry_run:
            publish(path, json.dumps(work, ensure_ascii=False, indent=2) + "\n", before)
        return work

    def add_dir_resource(self, args, work):
        """在目标 Work 排他锁内追加本地普通目录资源（kind='dir'），含防提权、双清单兼容与双写回滚。"""
        work_name = slug(work["name"])
        raw_dir_path = text(getattr(args, "dir_path", None), 1024)
        mode = getattr(args, "mode", None)
        rev = getattr(args, "rev", None)
        raw_key = getattr(args, "key", None)
        dry_run = bool(getattr(args, "dry_run", False))

        require(mode in ("reference", "active"), "必须显式指定 --mode（reference 或 active）。")
        require(type(rev) is int, "--rev 必须是整数。")
        key_hash = digest(text(raw_key, 128)) if raw_key is not None else None
        fp = digest({
            "op": "resource_add",
            "work": work_name,
            "dir_path": raw_dir_path,
            "mode": mode,
            "rev": rev,
        })

        with _work_locked(ROOT / "work" / work_name) as work_dir:
            work_path = safe(work_dir / "config/work.json")
            work_before = read(work_path)
            try:
                latest_work = json.loads(work_before)
            except ValueError as exc:
                raise Error("INVALID_DATA", f"Work {work_name} 配置 JSON 无效：{exc}") from None
            require(isinstance(latest_work, dict) and latest_work.get("name") == work_name
                    and latest_work.get("schema") == 1 and type(latest_work.get("rev")) is int,
                    "Work 清单无效。", "INVALID_DATA")
            require(latest_work.get("status") == "active", "已归档的 Work 只读。", "READ_ONLY")

            res_path = safe(work_dir / "config/resources.json")
            repo_path = safe(work_dir / "config/repos.json")
            if res_path.is_file():
                manifest_path, manifest_existed = res_path, True
            elif repo_path.is_file():
                manifest_path, manifest_existed = repo_path, True
            else:
                manifest_path, manifest_existed = res_path, False
            manifest_rel = str(manifest_path.relative_to(ROOT))
            manifest_before = read(manifest_path) if manifest_existed else None
            if manifest_existed:
                try:
                    manifest = json.loads(manifest_before)
                except ValueError as exc:
                    raise Error("INVALID_DATA", f"Work {work_name} 清单 JSON 无效：{exc}") from None
                catalog_index(manifest)
                existing_entries = list(_manifest_entries(manifest) or [])
            else:
                manifest = None
                existing_entries = []

            raw_reqs = latest_work.get("_requests")
            require(raw_reqs is None or isinstance(raw_reqs, dict), "Work 请求记录索引格式无效。", "INVALID_DATA")
            reqs = dict(raw_reqs or {})
            if key_hash and key_hash in reqs:
                rec = reqs[key_hash]
                require(isinstance(rec, dict) and isinstance(rec.get("hash"), str),
                        "Work 请求记录索引格式无效。", "INVALID_DATA")
                require(rec["hash"] == fp, "幂等键已经用于不同的请求。", "CONFLICT")
                replayed_alias = rec.get("alias")
                replayed_manifest = rec.get("manifest") or manifest_rel
                replayed_entry = next(
                    (dict(e, kind=e.get("kind", "git")) for e in existing_entries if e.get("alias") == replayed_alias),
                    None,
                )
                return {
                    "work": work_name,
                    "rev": latest_work["rev"],
                    "manifest": replayed_manifest,
                    "resource": replayed_entry,
                    "resources": list(latest_work.get("resources") or []),
                    "replayed": True,
                }

            expected(latest_work["rev"], rev)

            explicit_alias, resolved_dir = _parse_add_dir_spec(raw_dir_path)
            require(
                _dir_relation(resolved_dir, ROOT.resolve()) is None,
                "严禁挂载 Home Repo 根目录、其祖先目录或其内部任意路径。",
                "FORBIDDEN",
            )

            used_keys = set(latest_work.get("repos") or ()) | set(latest_work.get("resources") or ())
            for ex in existing_entries:
                if isinstance(ex, dict):
                    if ex.get("alias"):
                        used_keys.add(ex["alias"])
                    if ex.get("name"):
                        used_keys.add(ex["name"])

            dir_name = resolved_dir.name
            if explicit_alias is not None:
                alias = explicit_alias
            else:
                require(bool(_identifier(dir_name)),
                        f"目录名不是合法的资源标识：{dir_name}；请通过 ALIAS=PATH 指定合法别名。")
                alias = re.sub(r"[^a-zA-Z0-9._-]+", "-", dir_name).lower()
                require(bool(_identifier(alias)),
                        f"无法从目录名生成合法别名：{dir_name}；请通过 ALIAS=PATH 指定合法别名。")
            require(alias not in used_keys,
                    f"资源别名或名称已存在：{alias}；不同路径同名目录请通过 ALIAS=PATH 指定唯一别名。", "CONFLICT")
            name = dir_name if (_identifier(dir_name) and dir_name not in used_keys) else alias

            for ex in existing_entries:
                ex_path = _resolve_safe(ex.get("path"))
                if ex_path is None:
                    continue
                rel = _dir_relation(resolved_dir, ex_path)
                if rel is None:
                    continue
                ex_mode = ex.get("mode")
                ex_kind = ex.get("kind", "git")
                ex_alias = ex.get("alias") or ex.get("name") or "?"
                if mode == "active" and ex_mode == "reference":
                    raise Error(
                        "FORBIDDEN",
                        f"禁止提权：目标目录与已有只读资源 {ex_alias}（{ex_path}）存在路径重叠，不能以 active 模式挂载。",
                    )
                if rel == "same":
                    raise Error("CONFLICT", f"目标目录路径已挂载为资源 {ex_alias}：{resolved_dir}。")
                if ex_kind == "git":
                    raise Error(
                        "CONFLICT",
                        f"目标目录与已有代码仓库 {ex_alias}（{ex_path}）存在父子路径重叠，存在权限与工作树歧义。",
                    )
                if ex_mode == "active" or mode == "active":
                    raise Error(
                        "CONFLICT",
                        f"目标目录与已有可写目录资源 {ex_alias}（{ex_path}）存在父子路径重叠，存在权限边界歧义。",
                    )

            wt_base = _resolve_safe(manifest.get("worktreeBaseDir")) if isinstance(manifest, dict) else None
            if wt_base is not None and _dir_relation(resolved_dir, wt_base) is not None:
                raise Error("CONFLICT", f"目标目录与工作树目录（{wt_base}）存在路径重叠，不能挂载为普通目录资源。")

            new_entry = {
                "alias": alias,
                "name": name,
                "kind": "dir",
                "mode": mode,
                "path": str(resolved_dir),
            }
            if manifest_existed:
                list_key = "resources" if "resources" in manifest else "repos"
                updated_manifest = dict(manifest, **{list_key: [*manifest[list_key], new_entry]})
            else:
                updated_manifest = {
                    "baseDir": str(resolved_dir.parent),
                    "resources": [new_entry],
                }
            updated_catalog = catalog_index(updated_manifest)

            next_resources = _next_work_resources(latest_work, alias, preserve_entries=existing_entries)
            updated_work = dict(
                latest_work,
                resources=next_resources,
                rev=latest_work["rev"] + 1,
                updated=now(),
            )
            if key_hash:
                reqs[key_hash] = {"hash": fp, "alias": alias, "manifest": manifest_rel}
                while len(reqs) > MAX_WORK_REQUESTS:
                    del reqs[next(iter(reqs))]
                updated_work["_requests"] = reqs

            out = {
                "work": work_name,
                "rev": updated_work["rev"],
                "previous_rev": latest_work["rev"],
                "manifest": manifest_rel,
                "manifest_created": not manifest_existed,
                "resource": new_entry,
                "resources": next_resources,
                "replayed": False,
            }
            if dry_run:
                return out

            manifest_after = json.dumps(updated_manifest, ensure_ascii=False, indent=2) + "\n"
            work_after = json.dumps(updated_work, ensure_ascii=False, indent=2) + "\n"
            publish(manifest_path, manifest_after, manifest_before)
            try:
                publish(work_path, work_after, work_before)
            except Exception as write_exc:
                try:
                    if manifest_existed:
                        publish(manifest_path, manifest_before, manifest_after)
                    else:
                        safe(manifest_path).unlink(missing_ok=True)
                        dir_fd = os.open(manifest_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
                except Exception as rb_exc:
                    missing_aliases = [a for a in next_resources if a not in (latest_work.get("resources") or ())]
                    recovery_cmd = " && ".join(
                        f"./wf --work {work_name} resource register {a} --rev {latest_work['rev'] + i}"
                        for i, a in enumerate(missing_aliases or [alias])
                    )
                    raise Error(
                        "UNAVAILABLE",
                        f"写入 work.json 失败（{write_exc}），且回滚清单 {manifest_rel} 也失败（{rb_exc}）；"
                        f"清单已写入新条目 {alias}，请核对清单后执行 {recovery_cmd} 恢复同步。",
                        manifest=manifest_rel,
                        alias=alias,
                        current_rev=latest_work["rev"],
                        rollback_failed=True,
                        recovery_cmd=recovery_cmd,
                    ) from None
                if isinstance(write_exc, Error):
                    raise write_exc
                raise Error(
                    "UNAVAILABLE",
                    f"写入 work.json 失败，已自动回滚清单 {manifest_rel}：{write_exc}",
                    manifest=manifest_rel,
                    rolled_back=True,
                ) from None
            self.manifests[work_name] = updated_manifest
            self.catalogs[work_name] = updated_catalog
            self.works[work_name] = updated_work
            return out

    def env(self, args, work):
        if args.action == "list":
            return [{"repo": r["alias"], "mode": r["mode"], "testPhases": r.get("testPhases", [])}
                    for r in self.repos(work)]
        if args.key == "guide":
            path = ROOT / "work" / work["name"] / "env/README.md"
            body = read(path)
            return dict(repo=None, topic="guide", version=hashlib.sha256(
                body.encode()).hexdigest()[:12], body=body)
        repo = self.repo(args.key, work)
        folder = ROOT / "work" / work["name"] / "env" / repo["name"]
        require(re.fullmatch(r"[a-z][a-z0-9-]*", args.topic), "无效的环境主题。")
        extra = {}
        if args.topic == "logs":
            path = folder / "config/logs.md"
        elif args.topic == "index":
            vroot = folder / "verification"
            froot = folder / "features"
            vtopics = sorted(p.parent.name for p in safe(vroot).glob("*/SKILL.md") if p.is_file()) if vroot.exists() else []
            ftopics = sorted(p.stem for p in safe(froot).glob("*.md") if p.is_file() and p.name != "README.md") if froot.exists() else []
            extra["topics"] = sorted(set(vtopics) | set(ftopics))
            vindex, findex = vroot / "README.md", froot / "README.md"
            path = vindex if vindex.exists() else findex
            require(path.exists(), "当前仓库未配置验证索引。", "NOT_FOUND")
        else:
            vpath = folder / "verification" / args.topic / "SKILL.md"
            fpath = folder / "features" / (args.topic + ".md")
            v_exists = safe(vpath).exists() if vpath.parent.exists() else False
            f_exists = safe(fpath).exists() if fpath.parent.exists() else False
            require(not (v_exists and f_exists), "验证剧本与功能地图存在同名冲突。", "INVALID_DATA")
            require(v_exists or f_exists, "当前仓库未找到该验证剧本或环境主题。", "NOT_FOUND")
            path = vpath if v_exists else fpath
            extra["source"] = "verification" if v_exists else "feature"
            if v_exists and (vpath.parent / "helpers").is_dir():
                hdir = safe(vpath.parent / "helpers")
                extra["helpers"] = sorted(p.name for p in hdir.iterdir() if safe(p).is_file() and not p.name.startswith("."))
        body = read(path)
        return dict(repo=args.key, topic=args.topic, version=hashlib.sha256(
            body.encode()).hexdigest()[:12], body=body, **extra)
