"""按当前 Home Repo 的清单解析仓库，不依赖调用目录。"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


RESERVED = {"tmp", "scripts", "env", "config", "verify", "ideas", "plans", "issues", "feedback", "archive",
            "tasks", "cases", "summaries", "suites", "cross-repo"}


def discover_works(root=ROOT):
    """统一发现全部活跃 Work（跳过软链接、已归档与损坏配置，供 doctor/check.sh/work_name 复用）。"""
    work_root = Path(root) / "work"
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
                    and isinstance(meta.get("env", {}), dict)):
                repos_cfg = entry / "config/repos.json"
                if repos_cfg.exists() or repos_cfg.is_symlink():
                    if repos_cfg.is_symlink() or not repos_cfg.is_file():
                        continue
                    # 旧版仅有 repos.json 的独立脚本仍可走下方 fallback。
                    from workflow.workspace import Error, catalog_index
                    try:
                        index = catalog_index(json.loads(repos_cfg.read_text(encoding="utf-8")))
                    except (Error, OSError, ValueError):
                        continue
                    if any(not isinstance(alias, str) or index.get(alias, {}).get("alias") != alias
                           for alias in meta["repos"]):
                        continue
                elif meta["repos"]:
                    continue
                active.append(entry.name)
        else:
            repos_cfg = entry / "config/repos.json"
            env_dir = entry / "env"
            if (repos_cfg.is_file() and not repos_cfg.is_symlink() and not repos_cfg.parent.is_symlink()) or (
                    env_dir.is_dir() and not env_dir.is_symlink()):
                fallback.append(entry.name)
    return active or fallback


def work_name(root=ROOT):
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


def manifest_path(work=None, root=ROOT):
    return Path(root) / "work" / (work or work_name(root)) / "config/repos.json"


def load_manifest(work=None, root=ROOT):
    return json.loads(manifest_path(work, root).read_text(encoding="utf-8"))


def repository(key, work=None, root=ROOT):
    manifest = load_manifest(work, root)
    matches = [r for r in manifest["repos"] if key in (r["name"], r["alias"])]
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
