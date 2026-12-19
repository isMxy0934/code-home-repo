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


def catalog_index(manifest):
    """按仓库名和别名建立唯一索引，发现、创建和登记使用同一套校验。"""
    require(isinstance(manifest, dict) and isinstance(manifest.get("repos"), list)
            and all(_absolute(manifest[k]) for k in ("baseDir", "worktreeBaseDir") if k in manifest),
            "仓库清单格式无效，目录需使用绝对路径。", "INVALID_DATA")
    index = {}
    for entry in manifest["repos"]:
        require(isinstance(entry, dict) and _identifier(entry.get("alias")) and _identifier(entry.get("name"))
                and entry.get("mode") in ("active", "reference") and _absolute(entry.get("path")),
                "仓库名称、别名、权限模式或绝对路径无效。", "INVALID_DATA")
        alias, name = entry["alias"], entry["name"]
        require(alias not in index and name not in index, "仓库名或别名冲突。", "INVALID_DATA")
        index[alias] = index[name] = dict(entry, branchPolicy=entry.get("branchPolicy", manifest.get("branchPolicy", {})))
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
        # 损坏清单中的名称也可能对应真实目录（如 .github），只允许单段路径用于拒绝误选。
        single_dir = isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name
        if (path and cwd.is_relative_to(path)) or (base and single_dir and cwd.is_relative_to(base / name)):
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
            if not folder.is_dir():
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
                        and isinstance(work.get("env", {}), dict),
                        "Work 清单无效。", "INVALID_DATA")
                self._index_manifest(name, required=bool(work["repos"]))
                for alias in work["repos"]:
                    require(self.catalog_repo(name, alias)["alias"] == alias, "Work 关联仓库需使用别名。", "INVALID_DATA")
                self.works[name] = work
            except (Error, OSError, ValueError, KeyError, TypeError) as exc:
                self.broken[raw_name] = str(exc)

    def _index_manifest(self, name, required):
        manifest = self._load_manifest(name, required)
        self.catalogs[name] = catalog_index(manifest)
        self.manifests[name] = manifest

    def _load_manifest(self, work_name, required=False):
        path = ROOT / "work" / work_name / "config/repos.json"
        if not safe(path).is_file():
            require(not required,
                    f"Work {work_name} 缺少独立仓库清单 work/{work_name}/config/repos.json（请按 V3.1 规范迁入该路径）。",
                    "REPO_NOT_FOUND")
            return {"repos": []}
        try:
            data = json.loads(read(path))
        except ValueError as exc:
            raise Error("INVALID_DATA", f"Work {work_name} 仓库清单 JSON 无效：{exc}")
        require(isinstance(data, dict) and isinstance(data.get("repos"), list),
                "仓库清单格式无效。", "INVALID_DATA")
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

    def rules(self, work):
        rel = f"work/{work['name']}/config/rules.md"
        path = ROOT / rel
        if not safe(path).is_file():
            return dict(work=work["name"], exists=False, path=rel, version=None, body="")
        body = read(path)
        return dict(work=work["name"], exists=True, path=rel,
                    version=hashlib.sha256(body.encode()).hexdigest()[:12], body=body)

    def _has_repos(self, work, keys):
        registered = self.repos(work)
        return all(any(k in (r["alias"], r["name"]) for r in registered) for k in keys)

    def _matches_cwd(self, work, cwd):
        name = work["name"]
        return (cwd.is_relative_to(ROOT / "work" / name)
                or _matches_repo(cwd, self.manifest(name), self.repos(work)))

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
            if _matches_repo(cwd, manifest, manifest["repos"]):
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
            task = getattr(args, "id", None) or task
        if not name:
            task = task or os.getenv("WF_TASK")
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
        if getattr(args, "alias", None) and args.alias != "cross-repo":
            repo = args.alias
        if (args.group == "repo" and args.action == "resolve") or (
                args.group == "env" and args.action == "show" and args.key != "guide"):
            repo = args.key
        keys = [repo] if isinstance(repo, str) else list(repo or [])

        # 若 cwd 明确属于已归档 Work（且不属任何活跃 Work），即使用户传了 --repo 也锁定该归档 Work，防止静默跨项目误写。
        if all_cwd and not active_cwd:
            candidates = all_cwd
        elif keys:
            pool = active_cwd if active_cwd else active
            matched = [w for w in pool if self._has_repos(w, keys)]
            require(matched, "仓库未登记，或不属于当前 Work。", "REPO_NOT_FOUND")
            candidates = matched
        elif active_cwd:
            candidates = active_cwd
        else:
            candidates = active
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
            aliases = list(dict.fromkeys(self.catalog_repo(name, key)["alias"] for key in args.repo)) if args.repo else []
            work = dict(name=name, schema=1, rev=1, status="active", repos=aliases, created=now())
            before = None
        else:
            path = ROOT / "work" / work["name"] / "config/work.json"
            before = read(path)
            require(json.loads(before) == work, "Work 已发生变化。", "CONFLICT")
            expected(work["rev"], args.rev)
            if args.group == "repo":
                require(work["status"] == "active", "已归档的 Work 只读。", "READ_ONLY")
                alias = self.catalog_repo(work["name"], args.key)["alias"]
                if alias in work["repos"]:
                    return work
                work = dict(work, repos=work["repos"] + [alias])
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
            return dict(repo=args.key, topic=args.topic, version=hashlib.sha256(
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
