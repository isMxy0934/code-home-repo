"""Pack 级第三方开源 Skill 清单（vendor-skills.json）的共享校验与只读本机检查模块。"""
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
TOP_KEYS = frozenset(("schema", "skills"))
ITEM_KEYS = frozenset(("id", "repo", "subpaths", "url", "path", "purpose", "optional"))
VENDOR_ROOT_REL = Path(".local/vendor-skills")


def valid_id(value):
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


def validate_https_url(value, label):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} 必须是非空 HTTPS URL 且不含首尾空白")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{label} 不得包含空白或控制字符")
    if "?" in value or "#" in value:
        raise ValueError(f"{label} 不得包含 query 或 fragment")
    parsed = urlsplit(value)
    if parsed.scheme != "https":
        raise ValueError(f"{label} 仅允许 https:// 协议")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} 禁止包含内嵌凭据")
    host = parsed.hostname or ""
    if (
        not host
        or "." not in host
        or ".." in host
        or not HOST_RE.fullmatch(host)
        or host.startswith(".")
        or host.endswith(".")
        or parsed.netloc != host
    ):
        raise ValueError(f"{label} 主机名无效")
    segs = [s for s in parsed.path.split("/") if s]
    if not segs or any(s in (".", "..") for s in segs):
        raise ValueError(f"{label} 缺少有效的仓库路径")
    return value


def validate_subpath(value, label):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} 必须是非空相对路径")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{label} 不得包含控制字符")
    if "\\" in value or value.startswith("/"):
        raise ValueError(f"{label} 格式不安全")
    if any(ch in value for ch in ("*", "?", "[", "]")):
        raise ValueError(f"{label} 禁止包含通配符")
    parts = value.split("/")
    if any(p in ("", ".", "..", ".git") or p.startswith("-") for p in parts):
        raise ValueError(f"{label} 包含非法路径段")
    return "/".join(parts)


def validate_subpaths(value, label):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} 必须是非空相对路径数组")
    normalized = []
    seen = set()
    for idx, raw in enumerate(value):
        sp = validate_subpath(raw, f"{label}[{idx}]")
        if sp in seen:
            raise ValueError(f"{label} 存在重复子路径：{sp}")
        seen.add(sp)
        normalized.append(sp)
    paths = [Path(sp) for sp in normalized]
    for i, pa in enumerate(paths):
        for j in range(i + 1, len(paths)):
            pb = paths[j]
            if pa.is_relative_to(pb) or pb.is_relative_to(pa):
                raise ValueError(f"{label} 存在父子重叠子路径：{normalized[i]} 与 {normalized[j]}")
    return normalized


def load_manifest(manifest_path, root):
    """读取并严格校验单个 packs/<pack>/vendor-skills.json，返回条目列表。"""
    root_p = Path(root).resolve()
    path = Path(manifest_path)
    rel = path.relative_to(root_p).as_posix() if path.is_relative_to(root_p) else str(path)
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ValueError(f"{rel} 不是普通文件或路径含软链接")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"{rel} 解析失败：{exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{rel} 顶层必须是 JSON 对象")
    unknown_top = set(data) - TOP_KEYS
    if unknown_top:
        raise ValueError(f"{rel} 存在未允许的顶层字段：{', '.join(sorted(unknown_top))}")
    if type(data.get("schema")) is not int or data["schema"] != 1:
        raise ValueError(f"{rel} 仅支持 schema=1")
    raw_skills = data.get("skills")
    if not isinstance(raw_skills, list):
        raise ValueError(f"{rel} 的 skills 必须是数组")

    seen_ids = set()
    entries = []
    for idx, item in enumerate(raw_skills):
        label = f"{rel}:skills[{idx}]"
        if not isinstance(item, dict):
            raise ValueError(f"{label} 必须是对象")
        unknown_item = set(item) - ITEM_KEYS
        if unknown_item:
            raise ValueError(f"{label} 存在未允许字段：{', '.join(sorted(unknown_item))}")
        sid = item.get("id")
        if not valid_id(sid):
            raise ValueError(f"{label}.id 格式无效")
        if sid in seen_ids:
            raise ValueError(f"{rel} 存在重复的第三方 Skill id：{sid}")
        seen_ids.add(sid)
        repo = validate_https_url(item.get("repo"), f"{label}.repo")
        url = validate_https_url(item["url"], f"{label}.url") if "url" in item else repo
        subpaths = validate_subpaths(item["subpaths"], f"{label}.subpaths") if "subpaths" in item else None
        expected_path = (VENDOR_ROOT_REL / sid).as_posix()
        raw_path = item.get("path")
        if raw_path != expected_path:
            raise ValueError(f"{label}.path 必须精确等于 {expected_path}")
        purpose = item.get("purpose")
        if not isinstance(purpose, str) or not purpose.strip() or "\0" in purpose:
            raise ValueError(f"{label}.purpose 必须是非空字符串")
        optional = item.get("optional")
        if type(optional) is not bool:
            raise ValueError(f"{label}.optional 必须是布尔值")
        entries.append(dict(
            id=sid,
            repo=repo,
            url=url,
            subpaths=subpaths,
            path=expected_path,
            purpose=purpose.strip(),
            optional=optional,
        ))
    return entries


def discover_pack_manifests(root):
    """发现并列出全部 packs/*/vendor-skills.json（返回 [(pack_name, Path), ...]）。"""
    root_p = Path(root).resolve()
    packs_root = root_p / "packs"
    found = []
    if not packs_root.is_dir() or packs_root.is_symlink():
        return found
    for pdir in sorted(packs_root.iterdir()):
        if not pdir.is_dir() or pdir.is_symlink() or pdir.name.startswith("."):
            continue
        mf = pdir / "vendor-skills.json"
        if mf.exists() or mf.is_symlink():
            found.append((pdir.name, mf))
    return found


def pack_manifest_path(root, pack):
    if not valid_id(pack):
        raise ValueError(f"Pack 名称无效：{pack}")
    return Path(root).resolve() / "packs" / pack / "vendor-skills.json"


def check_chain_no_symlink(root_p, rel_path):
    root_resolved = Path(root_p).resolve()
    cur = root_resolved
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return f"{cur.relative_to(root_resolved).as_posix()} 包含软链接"
    return None


def _scan_dir_skills(root_p, scan_rel):
    sym_err = check_chain_no_symlink(root_p, scan_rel)
    if sym_err:
        return None, sym_err
    scan_root = root_p / scan_rel
    if not scan_root.is_dir():
        return None, f"{scan_rel} 缺失或不是目录"
    count = 0
    for cur_dir, dirnames, filenames in os.walk(scan_root, followlinks=False):
        cur_p = Path(cur_dir)
        kept = []
        for d in sorted(dirnames):
            dp = cur_p / d
            if dp.is_symlink():
                return None, f"{dp.relative_to(root_p).as_posix()} 包含软链接"
            if d == ".git":
                continue
            kept.append(d)
        dirnames[:] = kept
        for fname in sorted(filenames):
            fp = cur_p / fname
            if fp.is_symlink():
                return None, f"{fp.relative_to(root_p).as_posix()} 包含软链接"
            if fname == "SKILL.md" and fp.is_file():
                count += 1
    if count == 0:
        return None, f"{scan_rel} 下未找到任何 SKILL.md"
    return count, None


def check_installed(root, entry):
    """只读检查单个第三方 Skill 在 .local/vendor-skills/<id> 下的安装完整性与安全性（支持逐条 subpaths 核验）。"""
    root_p = Path(root).resolve()
    rel = entry["path"]
    sym_err = check_chain_no_symlink(root_p, rel)
    if sym_err:
        return dict(status="invalid", reason=sym_err, skill_count=0)
    target = root_p / rel
    if not target.exists():
        return dict(status="missing", reason=None, skill_count=0)
    if not target.is_dir():
        return dict(status="invalid", reason=f"{rel} 不是目录", skill_count=0)
    if target.resolve() != target or not target.resolve().is_relative_to(root_p / VENDOR_ROOT_REL):
        return dict(status="invalid", reason=f"{rel} 路径越界", skill_count=0)
    if (target / ".git").is_symlink():
        return dict(status="invalid", reason=f"{rel}/.git 包含软链接", skill_count=0)

    subpaths = entry.get("subpaths")
    scan_rels = [(Path(rel) / sp).as_posix() for sp in subpaths] if subpaths else [rel]
    total_count = 0
    for scan_rel in scan_rels:
        count, err = _scan_dir_skills(root_p, scan_rel)
        if err:
            return dict(status="invalid", reason=err, skill_count=0)
        total_count += count
    return dict(status="installed", reason=None, skill_count=total_count)
