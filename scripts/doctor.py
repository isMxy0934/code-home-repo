#!/usr/bin/env python3
"""离线检查 Home Repo。默认检查可移植配置，--local 额外核对本机检出。"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from project import ROOT, remote_id, work_name
import vendor_skills as vs


def strings(values):
    return isinstance(values, list) and all(isinstance(v, str) and v.strip() and "\0" not in v for v in values)


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[\w][\w.-]*", value)


class Doctor:
    def __init__(self, root):
        self.root = root.resolve()
        self.work = work_name(self.root)
        self.env = self.root / "work" / self.work / "env"
        self.errors, self.warnings = [], []
        self.repos = {}
        self.dir_resources = {}
        self.skills = {}
        self.core_skills = {}
        self.vendor_manifests = {}
        self.vendor_skills_report = None
        res_rel = f"work/{self.work}/config/resources.json"
        repo_rel = f"work/{self.work}/config/repos.json"
        self.manifest_rel = res_rel if (self.root / res_rel).is_file() else repo_rel
        self.work_meta = self.config(f"work/{self.work}/config/work.json") if (
            self.root / f"work/{self.work}/config/work.json").is_file() else {}
        self.aliases = json.loads(os.environ["WF_ALIASES"]) if "WF_ALIASES" in os.environ else None

    def read(self, name):
        try:
            path = self.root / name
            if not path.is_file() or path.resolve() != path:
                self.errors.append(f"{name} 不是普通文件或路径含软链接")
                return ""
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            self.errors.append(f"{name} 无法读取 ({exc})")
            return ""

    def config(self, name):
        try:
            data = json.loads(self.read(name))
            if isinstance(data, dict):
                return data
            self.errors.append(f"{name} 顶层必须是对象")
        except ValueError as exc:
            self.errors.append(f"{name} 格式错误 ({exc})")
        return {}

    def _check_workflow_skills(self, wf, label, work_ctx, wf_packs, wf_core):
        for tname, tspec in wf.task_types.items():
            for sname, sspec in tspec.stages.items():
                for skill_name in sspec.skills:
                    try:
                        hit = wf_packs.resolve_skill_path(skill_name, work_ctx, root=self.root)
                    except wf_core.Error as exc:
                        self.errors.append(f"{label} ({tname}/{sname}) Skill {skill_name} 校验失败：{exc}")
                        continue
                    if hit is None:
                        self.errors.append(f"{label} ({tname}/{sname}) 引用了不存在的 Skill：{skill_name}")

    def check_manifest(self):
        # 校验当前 Work 的声明式 workflow.json 与 Pack 合法性（含不可降级门禁与 Skill 存在性）
        from workflow import core as wf_core, packs as wf_packs
        work_ctx = {**self.work_meta, "name": self.work}
        wf = None
        try:
            wf = wf_packs.resolve_workflow(work_ctx, root=self.root)
            self._check_workflow_skills(wf, f"work/{self.work} workflow.json", work_ctx, wf_packs, wf_core)
        except wf_core.Error as exc:
            self.errors.append(f"work/{self.work} workflow.json 校验失败：{exc}")

        packs_root = self.root / "packs"
        if packs_root.is_dir() and not packs_root.is_symlink():
            for pdir in sorted(packs_root.iterdir()):
                if not pdir.is_dir() or pdir.is_symlink() or pdir.name.startswith("."):
                    continue
                wf_file = pdir / "workflow.json"
                if not wf_file.exists() and not wf_file.is_symlink():
                    continue
                try:
                    pwf = wf_packs.pack_workflow(pdir.name, root=self.root)
                    self._check_workflow_skills(pwf, f"packs/{pdir.name}/workflow.json",
                                                {"pack": pdir.name}, wf_packs, wf_core)
                except wf_core.Error as exc:
                    self.errors.append(f"packs/{pdir.name}/workflow.json 校验失败：{exc}")

        for pname, mf in vs.discover_pack_manifests(self.root):
            try:
                self.vendor_manifests[pname] = vs.load_manifest(mf, self.root)
            except ValueError as exc:
                self.errors.append(f"packs/{pname}/vendor-skills.json 校验失败：{exc}")

        no_repo_work = isinstance(self.work_meta.get("repos"), list) and len(self.work_meta["repos"]) == 0
        has_manifest = (self.root / self.manifest_rel).is_file()
        config = self.config(self.manifest_rel) if has_manifest else {}
        pack_name = (self.work_meta.get("pack") or "coding") if isinstance(self.work_meta, dict) else "coding"
        wf_cfg = self.config("scripts/workflow.json") if (pack_name == "coding" and (self.root / "scripts/workflow.json").is_file()) else {}
        self.commands = wf_cfg.get("workflowCommands", config.get("workflowCommands", {}))
        if not isinstance(self.commands, dict):
            self.errors.append("workflowCommands 应按工作流列出必需命令")
            self.commands = {}
        if no_repo_work and not has_manifest:
            return
        for key in ("baseDir", "worktreeBaseDir"):
            if key in config or not no_repo_work:
                if not isinstance(config.get(key), str) or not Path(config[key]).is_absolute():
                    self.errors.append(f"{self.manifest_rel} {key} 需要绝对路径")
        policy = config.get("branchPolicy", {})
        entries = config.get("resources") if "resources" in config else config.get("repos")
        if not isinstance(entries, list) or (not entries and not no_repo_work):
            self.errors.append(f"{self.manifest_rel} 缺少仓库列表")
            return
        keys, paths = set(), set()
        for i, repo in enumerate(entries):
            if not isinstance(repo, dict) or not all(identifier(repo.get(k)) for k in ("name", "alias")):
                self.errors.append(f"repos[{i}] 缺少有效的 name 或 alias")
                continue
            name, alias = repo["name"], repo["alias"]
            kind = repo.get("kind", "git")
            if kind not in ("git", "dir"):
                self.errors.append(f"{name} kind 应为 git 或 dir")
            if keys & {name, alias}:
                self.errors.append(f"{name} 仓库名或别名冲突 ({alias})")
            keys.update((name, alias))
            if repo.get("mode") not in ("active", "reference"):
                self.errors.append(f"{name} mode 应为 active 或 reference")
            path = repo.get("path")
            if not isinstance(path, str) or not path.strip():
                self.errors.append(f"{name} 缺少 path")
            else:
                if "\0" in path or not Path(path).is_absolute() or os.path.normpath(path) in paths:
                    self.errors.append(f"{name} path 非绝对路径或重复")
                paths.add(os.path.normpath(path))
            if kind != "git":
                if kind == "dir":
                    self.dir_resources[name] = repo
                continue
            self.repos[name] = repo
            for key in ("remote", "defaultBranch"):
                if not isinstance(repo.get(key), str) or not repo[key].strip():
                    self.errors.append(f"{name} 缺少 {key}")
            branch = repo.get("defaultBranch")
            if isinstance(branch, str) and ("\0" in branch or branch.startswith("-") or subprocess.run(
                    ["git", "check-ref-format", "refs/heads/" + branch],
                    capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")).returncode):
                self.errors.append(f"{name} defaultBranch 无效")
            context = repo.get("contextFiles")
            if not strings(context) or any(Path(f).is_absolute() or ".." in Path(f).parts for f in context):
                self.errors.append(f"{name} contextFiles 需要仓库内的相对路径列表")
            rule = repo.get("branchPolicy", policy)
            if (not isinstance(rule, dict) or rule.get("style") not in (None, "kebab-case")
                    or not strings(rule.get("disallowedPrefixes", []))
                    or not isinstance(rule.get("quickDeployPrefix", ""), str)):
                self.errors.append(f"{name} branchPolicy 配置无效")
            if repo.get("mode") == "active" and (self.aliases is None or alias in self.aliases):
                runner = self.env / name / "local/test.sh"
                phases = repo.get("testPhases")
                if phases is None:
                    self.warnings.append(
                        f"{name} 未声明 testPhases，无法使用推送门禁与 delivery 交付完成检查"
                        f"（请在 {self.manifest_rel} 声明 testPhases 并提供可执行 work/{self.work}/env/{name}/local/test.sh）"
                    )
                elif not strings(phases) or not phases or len(set(phases)) != len(phases):
                    self.errors.append(f"{name} testPhases 应为非空且不重复的阶段列表")
                elif not runner.is_file() or not os.access(runner, os.X_OK):
                    self.errors.append(f"{name} 已配置测试门禁但缺少可执行的 local/test.sh")
                light_phases = repo.get("lightTestPhases")
                if light_phases is not None:
                    if (not strings(light_phases) or not light_phases
                            or len(set(light_phases)) != len(light_phases)
                            or not isinstance(phases, list) or not set(light_phases) <= set(phases)):
                        self.errors.append(f"{name} lightTestPhases 应为 testPhases 的非空无重复子集")
        if wf is not None and wf.autonomy.mode == "closed-loop":
            allowed = self.aliases if self.aliases is not None else (
                self.work_meta.get("repos") if isinstance(self.work_meta.get("repos"), list) else None
            )
            for repo in self.repos.values():
                if (allowed is None or repo["alias"] in allowed) and repo.get("defaultBranch") == wf.autonomy.target_branch:
                    self.errors.append(
                        f"{repo['name']} autonomy.target_branch ({wf.autonomy.target_branch}) 不能等于默认分支 {repo['defaultBranch']}"
                    )

    def check_local(self, repo):
        name = repo["name"]
        path = Path(repo["path"])
        git_env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        def git(*args):
            result = subprocess.run(["git", "--no-optional-locks", "-C", path, *args],
                                    text=True, capture_output=True, env=git_env)
            return result.stdout.strip() if not result.returncode else ""
        if not path.is_dir() or Path(git("rev-parse", "--show-toplevel") or "/").resolve() != path.resolve():
            self.errors.append(f"{name} 本机 Git 根目录缺失或不匹配 ({path})")
            return
        if remote_id(git("remote", "get-url", "origin")) != remote_id(repo["remote"]):
            self.errors.append(f"{name} origin 与清单不符")
        if repo["mode"] == "active":
            targets = git("remote", "get-url", "--push", "--all", "origin").splitlines()
            if len(targets) != 1 or remote_id(targets[0]) != remote_id(repo["remote"]):
                self.errors.append(f"{name} origin 推送目标与清单不一致")
        branch = repo["defaultBranch"]
        if not git("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"):
            self.warnings.append(f"{name} 缺少本地跟踪引用 origin/{branch}，未访问远端")
        for file in repo["contextFiles"]:
            if not (path / file).is_file():
                self.errors.append(f"{name} 缺少上下文文件 {file}")

    def _check_skill_root(self, base, docs, *, register_core=False, register=False):
        if base.is_symlink():
            self.errors.append(f"{base.relative_to(self.root)} 包含软链接")
            return
        if not base.is_dir():
            return
        for folder in sorted(base.iterdir()):
            if folder.name.startswith("."):
                continue
            if folder.is_symlink():
                self.errors.append(f"{folder.relative_to(self.root)} 包含软链接")
                continue
            if not folder.is_dir():
                continue
            skill_md = folder / "SKILL.md"
            if not skill_md.is_file():
                if not register_core or folder.name.startswith("wf-"):
                    self.errors.append(f"{folder.relative_to(self.root)} 缺少 SKILL.md")
                continue
            name = folder.name
            key = str(skill_md.relative_to(self.root))
            text = docs[key] = self.read(key)
            head = re.match(r"^---\n(.*?)\n---(?:\n|$)", text, re.S)
            fields = re.findall(r"^(name|description):[ \t]*(.*)$", head[1] if head else "", re.M)
            data = {k: v.strip().strip("\"'") for k, v in fields}
            if len(fields) != 2 or data.get("name") != name or not data.get("description"):
                self.errors.append(f"{key} 元数据 name / description 缺失、重复或目录名不符")
            if register_core:
                self.core_skills[name] = key
            if register_core or register:
                self.skills[name] = key

    def check_docs(self):
        docs = {"AGENTS.md": self.read("AGENTS.md"), "README.md": self.read("README.md")}
        self._check_skill_root(self.root / ".agents/skills", docs, register_core=True)
        packs_root = self.root / "packs"
        if packs_root.is_dir() and not packs_root.is_symlink():
            for pdir in sorted(packs_root.iterdir()):
                if pdir.is_dir() and not pdir.is_symlink() and not pdir.name.startswith("."):
                    self._check_skill_root(pdir / "skills", docs, register=True)
        self._check_skill_root(self.root / "work" / self.work / "skills", docs, register=True)
        for name, commands in self.commands.items():
            if name not in self.skills:
                self.errors.append(f"workflowCommands 引用了不存在的工作流 {name}")
                continue
            if not strings(commands) or not commands:
                self.errors.append(f"workflowCommands.{name} 需要非空命令列表")
                continue
            key = self.skills[name]
            body = re.sub(r"<!--.*?-->", "", docs[key], flags=re.S)
            missing = [cmd for cmd in commands if not re.search(
                r"(?<![\w./-])(?:\./)?" + re.escape(cmd) + r"(?![\w./-])", body)]
            if missing:
                self.errors.append(f"{key} 缺少必需命令 {', '.join(missing)}")
        if not self.core_skills:
            self.errors.append(".agents/skills 未找到工作流")
        if (self.root / ".agents/rules/core-workflow.md").exists():
            docs[".agents/rules/core-workflow.md"] = self.read(".agents/rules/core-workflow.md")
        rules_rel = f"work/{self.work}/config/rules.md"
        if (self.root / rules_rel).exists():
            docs[rules_rel] = self.read(rules_rel)
        pdir = self.root / "work/_personal"
        if pdir.is_symlink():
            self.errors.append("work/_personal 包含软链接")
        else:
            pr_path = pdir / "rules.md"
            if pr_path.exists() or pr_path.is_symlink():
                if pr_path.is_symlink() or not pr_path.is_file() or pr_path.resolve() != pr_path or pr_path.stat().st_nlink != 1:
                    self.errors.append("work/_personal/rules.md 不是普通文件或包含软/硬链接")
                else:
                    pr_text = self.read("work/_personal/rules.md")
                    if pr_text and len(pr_text.splitlines()) > 60:
                        self.warnings.append("work/_personal/rules.md 超过 60 行，建议精简并把具体经验沉淀到 Case 或 Skill")
        for path in self.env.glob("README.md"):
            key = str(path.relative_to(self.root))
            docs[key] = self.read(key)
        for folder in sorted(self.env.glob("*/features")):
            if not folder.is_dir():
                continue
            if not (folder / "README.md").is_file():
                self.errors.append(f"{folder.relative_to(self.root)} 缺少功能验证地图索引 README.md")
            for path in sorted(folder.rglob("*.md")):
                if path.is_file():
                    key = str(path.relative_to(self.root))
                    docs[key] = self.read(key)
        work_dir = self.env.parent
        for folder in sorted(self.env.glob("*/verification")):
            if not folder.is_dir():
                continue
            repo_env = folder.parent
            if not (folder / "README.md").is_file() and not (repo_env / "features/README.md").is_file():
                self.errors.append(f"{folder.relative_to(self.root)} 缺少验证索引 README.md")
            for path in sorted(folder.rglob("*.md")):
                if path.is_file():
                    key = str(path.relative_to(self.root))
                    docs[key] = self.read(key)
            for skill_md in sorted(folder.glob("*/SKILL.md")):
                topic = skill_md.parent.name
                if (repo_env / "features" / f"{topic}.md").exists():
                    self.errors.append(f"{skill_md.relative_to(self.root)} 与 features/{topic}.md 同名冲突")
                text = docs.get(str(skill_md.relative_to(self.root)), "")
                def check_pinned(kind_label, folder_name, ref_id, ver_str):
                    target = work_dir / folder_name / f"{ref_id}.md"
                    if not target.is_file():
                        self.errors.append(f"{skill_md.relative_to(self.root)} 引用了不存在的{kind_label} {ref_id}@{ver_str}")
                        return
                    raw_doc = self.read(target.relative_to(self.root))
                    if not raw_doc:
                        return
                    head = raw_doc.partition("\n---\n")[0].removeprefix("---\n")
                    try:
                        meta = json.loads(head)
                        versions = meta.get("versions") if isinstance(meta, dict) else None
                        if not isinstance(versions, list):
                            raise ValueError("missing versions list")
                        if int(ver_str) > len(versions):
                            self.errors.append(f"{skill_md.relative_to(self.root)} 引用的{kind_label}版本未发布 {ref_id}@{ver_str}")
                    except ValueError:
                        self.errors.append(f"{target.relative_to(self.root)} 格式无效")

                for cid, ver in set(re.findall(r"\b(CASE-[a-f0-9]{12})@([1-9][0-9]*)(?![\w.-])", text)):
                    check_pinned("用例", "cases", cid, ver)
                suite_refs = set(re.findall(r"(?:--suite\s+|套件[：:\s]+)([a-z][a-z0-9-]*)@([1-9][0-9]*)(?![\w.-])", text))
                for line in text.splitlines():
                    for sname, ver in re.findall(r"`([a-z][a-z0-9-]*)@([1-9][0-9]*)`", line):
                        if ("套件" in line or re.search(r"\bsuite\b", line, re.I)
                                or (work_dir / "suites" / f"{sname}.md").is_file()):
                            suite_refs.add((sname, ver))
                for sname, ver in suite_refs:
                    check_pinned("套件", "suites", sname, ver)
                for hname in set(re.findall(r"(?<![\w/-])(?:\./)?helpers/([\w.-]+)\b", text)):
                    if not (skill_md.parent / "helpers" / hname).is_file():
                        self.errors.append(f"{skill_md.relative_to(self.root)} 引用了不存在的辅助脚本 helpers/{hname}")
                hroot = skill_md.parent / "helpers"
                if hroot.is_symlink():
                    self.errors.append(f"{hroot.relative_to(self.root)} 包含软链接")
                elif hroot.is_dir():
                    for helper in sorted(hroot.glob("*")):
                        if helper.name.startswith(".") or helper.name == "__pycache__":
                            continue
                        if helper.is_symlink() or not helper.is_file():
                            self.errors.append(f"{helper.relative_to(self.root)} 不是普通文件或包含软链接")
                            continue
                        if helper.suffix in (".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".json", ".md", ".txt", ".sql", ""):
                            for n, line in enumerate(self.read(helper).splitlines(), 1):
                                if re.search(r"/(?:Users|home)/[^/\s]+/", line):
                                    self.warnings.append(f"{helper.relative_to(self.root)}:{n} 写死了用户目录")
        for key, text in docs.items():
            for line_no, line in enumerate(text.splitlines(), 1):
                source = f"{key}:{line_no}"
                for ref in set(re.findall(r"(?<![\w-])wf-[a-z0-9]+(?:-[a-z0-9]+)*(?![\w-])", line)):
                    if ref == "wf-mcp":  # 根目录 stdio MCP 可执行入口，非 wf-* Skill
                        continue
                    if ref not in self.skills:
                        self.errors.append(f"{source} 未找到工作流 {ref}")
                for link in re.findall(r"\]\(([^) ]+)\)", line):
                    if link.startswith(("#", "http:", "https:", "mailto:")) or "<" in link:
                        continue
                    if not (self.root / key).parent.joinpath(link.split("#")[0]).exists():
                        self.errors.append(f"{source} 本地链接失效 {link}")
                for ref in re.findall(r"(?<![\w/-])(?:\./)?((?:scripts|work|packs|\.agents)/[\w./-]+\.(?:md|sh|py|json))\b", line):
                    if "..." in ref or re.match(r"^work/[^/]+/env/.+/logs/", ref):
                        continue
                    if not (self.root / ref).is_file():
                        self.errors.append(f"{source} 找不到 {ref}")
                    elif "./" + ref in line and ref.endswith((".sh", ".py")) and not os.access(self.root / ref, os.X_OK):
                        self.errors.append(f"{source} 脚本不可执行 {ref}")

    def check_adapters(self):
        for path in sorted(self.env.glob("*/")):
            if not path.is_dir() or path.name == "cross-repo":
                continue
            if path.name not in self.repos and any((path / d).is_dir() for d in ("local", "config", "features", "verification")):
                self.warnings.append(f"{self.env.relative_to(self.root)}/{path.name} 未在仓库清单中登记，可能是旧项目配置")
            logs = path / "config/logs.md"
            if logs.is_file():
                text = self.read(logs)
                queries = re.findall(r"^\|[^|]+\|\s*`([\w.-]+)`\s*\|[^|]+\|\s*`([^`]+)`", text, re.M)
                if not queries:
                    self.errors.append(f"{path.name} logs.md 缺少环境和查询表格")
                for env, query in queries:
                    if (not re.search(r"(?:^|\s)service:[\w.-]+(?=\s|$)", query)
                            or re.findall(r"(?:^|\s)env:(\S+)", query) != [env]):
                        self.errors.append(f"{path.name} logs.md 的 {env} 行缺少服务或环境不一致")
        patterns = [(self.root / "scripts", "*.sh"), (self.root / "scripts", "*.py")]
        patterns.extend((self.env, pat) for pat in ("*.py", "*/*.sh", "*/local/*.sh", "*/local/*.py"))
        for base, pattern in patterns:
            for file in base.glob(pattern):
                if file.name.startswith(".") or not file.is_file() or file.is_symlink():
                    continue
                for n, line in enumerate(self.read(file).splitlines(), 1):
                    if file.suffix == ".sh":
                        bases = {"HERE": file.parent, "ENV_ROOT": self.env, "SCRIPTS": self.root / "scripts"}
                        for var, ref in re.findall(r"\$\{?(HERE|ENV_ROOT|SCRIPTS)\}?/([\w./-]+\.(?:sh|py))\b", line):
                            if not (bases[var] / ref).is_file():
                                self.errors.append(f"{file.relative_to(self.root)}:{n} 缺少 {ref}")
                    if re.search(r"/(?:Users|home)/[^/\s]+/", line):
                        self.warnings.append(f"{file.relative_to(self.root)}:{n} 写死了用户目录")
        hooks = self.root / ".agents/hooks.json"
        if hooks.is_file():
            for group in self.config(hooks).values():
                if not isinstance(group, dict) or not isinstance(group.get("Stop", []), list):
                    self.errors.append(".agents/hooks.json 格式错误")
                    continue
                for item in group.get("Stop", []):
                    cmd = item.get("command") if isinstance(item, dict) else None
                    if not isinstance(cmd, str) or not cmd.strip():
                        self.errors.append(".agents/hooks.json 缺少 Stop command")
                    elif cmd.startswith(".") and not os.access(hooks.parent / cmd.split()[0], os.X_OK):
                        self.errors.append(".agents/hooks.json 的 Stop 脚本缺失或不可执行")

    def run(self, local):
        self.check_manifest()
        self.check_docs()
        self.check_adapters()
        if local and not self.errors:
            for repo in self.repos.values():
                if self.aliases is None or repo["alias"] in self.aliases:
                    self.check_local(repo)
            explicit_res = self.work_meta.get("resources") if isinstance(self.work_meta.get("resources"), list) else None
            for res in self.dir_resources.values():
                if explicit_res is not None and res["alias"] not in explicit_res:
                    continue
                path = Path(res["path"])
                if path.is_symlink() or not path.is_dir():
                    self.errors.append(f"{res['name']} 本地资源目录缺失或不可用 ({path})")
            pack_name = (self.work_meta.get("pack") or "coding") if isinstance(self.work_meta, dict) else "coding"
            if pack_name in self.vendor_manifests:
                installed, missing_optional, missing_required = [], [], []
                for entry in self.vendor_manifests[pack_name]:
                    chk = vs.check_installed(self.root, entry)
                    install_cmd = f"python3 scripts/sync_vendor_skills.py --pack {pack_name} --only {entry['id']}"
                    if chk["status"] == "installed":
                        installed.append(dict(id=entry["id"], path=entry["path"], skill_count=chk["skill_count"]))
                    elif chk["status"] == "missing":
                        item = dict(id=entry["id"], url=entry["url"], path=entry["path"], install_cmd=install_cmd)
                        if entry["optional"]:
                            missing_optional.append(item)
                        else:
                            missing_required.append(item)
                            self.errors.append(f"缺少必需第三方 Skill {entry['id']}（{entry['url']}），可运行：{install_cmd}")
                    else:
                        self.errors.append(f"第三方 Skill {entry['id']} 安装异常：{chk['reason']}")
                self.vendor_skills_report = dict(
                    installed=installed,
                    missing_optional=missing_optional,
                    missing_required=missing_required,
                )
        out = dict(repos=len(self.repos), skills=len(self.skills), errors=self.errors, warnings=self.warnings)
        if self.vendor_skills_report is not None:
            out["vendor_skills"] = self.vendor_skills_report
        return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="待检查的 Home Repo 根目录")
    parser.add_argument("--local", action="store_true", help="核对本机仓库、origin、跟踪引用与上下文路径")
    parser.add_argument("--strict", action="store_true", help="警告也返回非零退出码")
    parser.add_argument("--json", action="store_true", help="输出机器可读结果")
    args = parser.parse_args()
    report = Doctor(args.root).run(args.local)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for label, messages in (("错误", report["errors"]), ("警告", report["warnings"])):
            for message in messages:
                print(f"{label}  {message}")
        for item in (report.get("vendor_skills") or {}).get("missing_optional", ()):
            print(f"提示  缺少可选第三方 Skill {item['id']}（{item['url']}），可运行：{item['install_cmd']}")
        print(f"工作流检查  {report['repos']} 个仓库，{report['skills']} 个工作流，"
              f"{len(report['errors'])} 个错误，{len(report['warnings'])} 个警告")
    return int(bool(report["errors"] or args.strict and report["warnings"]))


if __name__ == "__main__":
    sys.exit(main())
