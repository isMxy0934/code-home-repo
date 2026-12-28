"""按当前 Home Repo 的清单解析仓库，不依赖调用目录。"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


RESERVED = {"tmp", "scripts", "env", "config", "verify", "ideas", "plans", "issues", "feedback", "archive",
            "tasks", "cases", "summaries", "suites", "cross-repo"}


def discover_works(root=None):
    """统一发现全部活跃 Work（跳过软链接、已归档与损坏配置，供 doctor/check.sh/work_name 复用）。"""
    work_root = (ROOT if root is None else Path(root)) / "work"
    if not work_root.is_dir() or work_root.is_symlink():
        return []
    active, fallback = [], []
    for entry in sorted(work_root.iterdir()):
        if (entry.is_symlink() or not entry.is_dir() or entry.name in RESERVED
                or not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", entry.name)):
            continue
        cfg = entry / "config/work.json"
        if cfg.exists() or cfg.is_symlink():
            if cfg.is_symlink() or not cfg.is_file():
                continue
            try:
                meta = json.loads(cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (isinstance(meta, dict) and meta.get("name") == entry.name
                    and meta.get("schema") == 1 and meta.get("status") == "active"
                    and type(meta.get("rev")) is int
                    and isinstance(meta.get("repos"), list)
                    and all(isinstance(alias, str) for alias in meta["repos"])
                    and len(meta["repos"]) == len(set(meta["repos"]))
                    and ("resources" not in meta or (
                        isinstance(meta["resources"], list)
                        and all(isinstance(alias, str) for alias in meta["resources"])
                        and len(meta["resources"]) == len(set(meta["resources"]))
                    ))
                    and ("pack" not in meta or (
                        isinstance(meta["pack"], str)
                        and bool(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", meta["pack"]))
                    ))
                    and isinstance(meta.get("env", {}), dict)):
                declared_aliases = [*meta["repos"], *meta.get("resources", [])]
                res_cfg = entry / "config/resources.json"
                repos_cfg = res_cfg if (res_cfg.exists() or res_cfg.is_symlink()) else (entry / "config/repos.json")
                if repos_cfg.exists() or repos_cfg.is_symlink():
                    if repos_cfg.is_symlink() or not repos_cfg.is_file():
                        continue
                    # 旧版仅有 repos.json 的独立脚本仍可走下方 fallback。
                    from workflow.workspace import Error, catalog_index
                    try:
                        index = catalog_index(json.loads(repos_cfg.read_text(encoding="utf-8")))
                    except (Error, OSError, ValueError):
                        continue
                    if any(not isinstance(alias, str)
                           or index.get(alias, {}).get("alias") != alias
                           or index.get(alias, {}).get("kind", "git") != "git"
                           for alias in meta["repos"]):
                        continue
                    if any(not isinstance(alias, str)
                           or index.get(alias, {}).get("alias") != alias
                           or index.get(alias, {}).get("kind", "git") == "git"
                           for alias in meta.get("resources", [])):
                        continue
                elif declared_aliases:
                    continue
                active.append(entry.name)
        else:
            repos_cfg = entry / "config/repos.json"
            env_dir = entry / "env"
            if (repos_cfg.is_file() and not repos_cfg.is_symlink() and not repos_cfg.parent.is_symlink()) or (
                    env_dir.is_dir() and not env_dir.is_symlink()):
                fallback.append(entry.name)
    return active or fallback


def work_name(root=None):
    root = ROOT if root is None else Path(root)
    name = os.environ.get("WF_WORK")
    if name is not None:
        if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name):
            raise ValueError("Work 名称无效")
        return name
    candidates = discover_works(root)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise ValueError("存在多个活跃 Work，请设置 WF_WORK 指定目标项目")
    raise ValueError("未找到可用的 Work，请先创建或设置 WF_WORK")


def manifest_path(work=None, root=None):
    root = ROOT if root is None else Path(root)
    w = work or work_name(root)
    res = root / "work" / w / "config/resources.json"
    if res.is_file() or res.is_symlink():
        return res
    return root / "work" / w / "config/repos.json"


def load_manifest(work=None, root=None):
    root = ROOT if root is None else Path(root)
    return json.loads(manifest_path(work, root).read_text(encoding="utf-8"))


def manifest_entries(manifest):
    if not isinstance(manifest, dict):
        return []
    entries = manifest.get("resources") if "resources" in manifest else manifest.get("repos", [])
    return entries if isinstance(entries, list) else []


def git_repos(manifest):
    return [r for r in manifest_entries(manifest) if isinstance(r, dict) and r.get("kind", "git") == "git"]


def load_work_meta(work, root=None):
    root = ROOT if root is None else Path(root)
    cfg = root / "work" / work / "config/work.json"
    if cfg.is_file() and not cfg.is_symlink():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def is_no_repo_work(work_meta):
    return isinstance(work_meta.get("repos"), list) and len(work_meta["repos"]) == 0


def filter_work_repos(repos, work_meta, env=None):
    env = os.environ if env is None else env
    if "WF_ALIASES" in env:
        try:
            allowed = set(json.loads(env["WF_ALIASES"]))
        except (ValueError, TypeError):
            allowed = set()
        return [r for r in repos if r.get("alias") in allowed]
    if isinstance(work_meta.get("repos"), list):
        allowed = set(work_meta["repos"])
        return [r for r in repos if r.get("alias") in allowed]
    return list(repos)


def repository(key, work=None, root=None):
    root = ROOT if root is None else Path(root)
    manifest = load_manifest(work, root)
    matches = [r for r in git_repos(manifest) if key in (r["name"], r["alias"])]
    if len(matches) != 1 or matches[0]["mode"] != "active":
        raise ValueError(f"无法唯一确定主力仓，请检查 {manifest_path(work, root)}")
    repo = dict(matches[0])
    if "branchPolicy" not in repo and "branchPolicy" in manifest:
        repo["branchPolicy"] = manifest["branchPolicy"]
    if not re.fullmatch(r"[\w][\w.-]*", repo["name"]) or not Path(repo["path"]).is_absolute():
        raise ValueError("仓库名或路径不合法")
    return repo


def remote_id(url):
    # 同一 Git 主机的 SSH 和 HTTPS 地址可互换。保留仓库路径的大小写。
    match = re.fullmatch(r"(?:https?://|ssh://|git@)(?:[^/@]+@)?([^/:]+)[:/](.+)", url)
    if match:
        return (match[1].lower(), match[2].rstrip("/").removesuffix(".git"))
    return url


if __name__ == "__main__":
    print(repository(sys.argv[1])["path"])
