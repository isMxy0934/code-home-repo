"""工作空间独立仓库清单与项目规则，选择仅在本次调用或当前进程环境中有效。"""
import hashlib
import json
import os
import re
from pathlib import Path

from .core import FOLDERS, ROOT, Error, expected, publish, read, require, safe, slug, now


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
                    if existing is None:
                        work = dict(work, resources=[alias])
                    else:
                        if alias in existing:
                            return work
                        work = dict(work, resources=existing + [alias])
            else:
                work = dict(work, status="archived" if args.action == "archive" else "active")
            work.update(rev=work["rev"] + 1, updated=now())
        if not args.dry_run:
            publish(path, json.dumps(work, ensure_ascii=False, indent=2) + "\n", before)
        return work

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
