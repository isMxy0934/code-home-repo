"""在临时项目验证工作树、测试门禁与项目迁移。只向本地临时裸仓推送。"""
import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from _fast_cli import _GATE_INPROCESS_LOCK, _GATE_SRC_BYTES, run_gate_inprocess, run_wf

ROOT = Path(__file__).resolve().parents[1]
_SG_TPL_LOCK = threading.Lock()
_SG_TPL = None


def _cleanup_sg_tpl():
    global _SG_TPL
    if _SG_TPL is not None:
        shutil.rmtree(_SG_TPL[0], ignore_errors=True)
        _SG_TPL = None


atexit.register(_cleanup_sg_tpl)


def write(file, content, executable=False):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    if executable:
        file.chmod(0o755)


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", path, "-c", "user.name=Test", "-c",
         "user.email=test@example.org", "-c", "commit.gpgsign=false", *args],
        text=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
    ).strip()


def strip_pack_skills(home):
    wf_file = home / "packs/coding/workflow.json"
    if wf_file.is_file():
        data = json.loads(wf_file.read_text(encoding="utf-8"))
        for tcfg in data.get("task_types", {}).values():
            for scfg in tcfg.get("stages", {}).values():
                scfg.pop("skills", None)
        wf_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    skills_dir = home / "packs/coding/skills"
    if skills_dir.exists():
        shutil.rmtree(skills_dir)


class Sandbox(unittest.TestCase):
    WORK = "demo"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "另一个 home"
        self.repo = self.base / "client repo"
        self.tree = self.base / "work trees/demo/topic"
        self.remote = self.base / "bare.git"
        self.scripts = self.home / "scripts"
        self.runner = self.home / "work" / self.WORK / "env/demo/local/test.sh"
        shutil.copytree(ROOT / "scripts", self.scripts, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "packs/coding", self.home / "packs/coding", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.entry = dict(alias="api", name="demo", path=str(self.repo), mode="active",
                          stack="Python", defaultBranch="main", remote=str(self.remote),
                          contextFiles=["GUIDE.md"], testPhases=["pytest"])
        self.config = dict(baseDir=str(self.base), worktreeBaseDir=str(self.base / "work trees"),
                           repos=[self.entry])
        self.save()
        write(self.runner, """#!/bin/sh
set -eu
test "$HOME_TEST_TREE" = "$PWD"
case "${1:-}" in
  broken) exit 1 ;;
  empty) exit 0 ;;
  zero) echo '{"pytest":0}' > "$HOME_TEST_RESULTS"; exit ;;
  changed) touch dirty ;;
esac
echo '{"pytest":2}' >> "$HOME_TEST_RESULTS"
""", True)

    def save(self):
        write(self.home / "work" / self.WORK / "config/repos.json", json.dumps(self.config))

    def setup_git(self):
        global _SG_TPL
        with _SG_TPL_LOCK:
            if _SG_TPL is None:
                tmp_dir = Path(tempfile.mkdtemp(prefix="wf-sg-tpl-"))
                tpl_bare = tmp_dir / "bare.git"
                tpl_repo = tmp_dir / "repo"
                git(tmp_dir, "init", "-q", "--bare", "-b", "main", tpl_bare)
                git(tmp_dir, "init", "-q", "-b", "main", tpl_repo)
                write(tpl_repo / "GUIDE.md", "hello")
                write(tpl_repo / ".gitignore", "scratch/\ntarget/\n.next/\nnode_modules/\n*.private\n")
                git(tpl_repo, "add", ".")
                git(tpl_repo, "commit", "-qm", "base")
                git(tpl_repo, "remote", "add", "origin", tpl_bare)
                git(tpl_repo, "push", "-q", "origin", "main")
                _SG_TPL = (tmp_dir, tpl_repo, tpl_bare)
            _, tpl_repo, tpl_bare = _SG_TPL
        shutil.copytree(tpl_bare, self.remote)
        shutil.copytree(tpl_repo, self.repo)
        cfg = self.repo / ".git/config"
        cfg.write_text(cfg.read_text(encoding="utf-8").replace(str(tpl_bare), str(self.remote)), encoding="utf-8")
        git(self.repo, "worktree", "add", "-qb", "topic", self.tree)

    def command(self, *args, ok=True, force_subprocess=False, **env):
        base_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("WF_GATE_", "HOME_TEST_"))
            and k not in ("WF_WORK", "WF_TASK", "WF_ALIASES", "WF_SUMMARY")
        }
        merged_env = {**base_env, **env}
        if not force_subprocess and args and Path(args[0]) == self.home / "wf":
            result = run_wf(self.home, args[1:], cwd=self.base, env=merged_env)
        elif (not force_subprocess and os.environ.get("WF_TEST_SUBPROCESS") != "1"
              and args and Path(args[0]) == self.scripts / "gate.py"
              and Path(args[0]).is_file() and Path(args[0]).read_bytes() == _GATE_SRC_BYTES
              and _GATE_INPROCESS_LOCK.acquire(blocking=False)):
            try:
                rc, out, err = run_gate_inprocess(args[0], args[1:], cwd=self.base, env=merged_env)
                result = subprocess.CompletedProcess(args, rc, out, err)
            finally:
                _GATE_INPROCESS_LOCK.release()
        else:
            result = subprocess.run(args, cwd=self.base, capture_output=True, text=True,
                                    env=merged_env)
        self.assertEqual(result.returncode == 0, ok, (args, result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result


class Removal(Sandbox):
    def setUp(self):
        super().setUp()
        self.setup_git()

    def remove(self, *flags, ok=False):
        return self.command(self.scripts / "worktree.sh", "remove", "api", self.tree, *flags, ok=ok)

    def test_private_artifacts_survive_even_force(self):
        for name in ("scratch/notes", "sub/target/draft", "a\nb.private"):
            file = self.tree / name
            write(file, "keep")
            self.remove()
            self.remove("--force")
            self.assertEqual(file.read_text(), "keep")
            file.unlink()

    def test_individual_file_under_tracked_target(self):
        write(self.tree / ".gitignore", "*.private\n")
        write(self.tree / "target/source", "tracked")
        git(self.tree, "add", ".")
        git(self.tree, "commit", "-qm", "target is source")
        write(self.tree / "target/notes.private", "keep")
        self.remove("--force")

    def test_global_attributes_warning_is_visible_and_nonblocking(self):
        attributes = self.base / ".attributes_global"
        attributes.symlink_to(attributes.name)
        git(self.repo, "config", "core.attributesFile", attributes)
        write(self.tree / "target/build", "cache")
        self.assertIn(".attributes_global", self.remove(ok=True).stderr)
        self.assertFalse(self.tree.exists())

    def test_ignore_scan_warning_blocks_even_force(self):
        exclude = self.base / "ignore"
        exclude.symlink_to(exclude.name)
        git(self.repo, "config", "core.excludesFile", exclude)
        self.assertIn(str(exclude), self.remove("--force").stderr)
        self.assertTrue(self.tree.exists())

    def test_finder_metadata_only(self):
        exclude = self.base / "ignore"
        write(exclude, "/.DS_Store\n")
        git(self.repo, "config", "core.excludesFile", exclude)
        write(self.tree / ".DS_Store", "ignored")
        write(self.tree / "nested/.DS_Store", "untracked")
        self.remove(ok=True)
        self.assertFalse(self.tree.exists())
        self.assertEqual(git(self.repo, "config", "core.excludesFile"), str(exclude))

    def test_finder_exception_does_not_hide_local_files(self):
        write(self.tree / ".DS_Store", "metadata")
        write(self.tree / "notes.private", "keep")
        self.remove()
        self.assertTrue((self.tree / "notes.private").exists())
        (self.tree / "notes.private").unlink()
        (self.tree / ".DS_Store").unlink()
        (self.tree / ".DS_Store").symlink_to(self.tree / "GUIDE.md")
        self.remove("--force")

    def test_cache_only(self):
        for cache in ("target", ".next", "node_modules"):
            write(self.tree / cache / "build", "cache")
        self.remove(ok=True)
        self.assertFalse(self.tree.exists())

    def test_tracked_changes_and_untracked_files(self):
        write(self.tree / "GUIDE.md", "changed")
        self.remove()
        git(self.tree, "restore", "GUIDE.md")
        write(self.tree / "draft", "keep")
        self.remove()
        self.assertTrue((self.tree / "draft").exists())

    def test_reference_and_main(self):
        self.command(self.scripts / "worktree.sh", "remove", "api", self.repo, ok=False)
        self.entry["mode"] = "reference"
        self.save()
        self.remove()

    def test_admin_generated_files_and_main_node_modules_symlink(self):
        write(self.tree / ".gitignore", "node_modules\nnext-env.d.ts\ntsconfig.tsbuildinfo\n")
        git(self.tree, "add", ".gitignore")
        git(self.tree, "commit", "-qm", "admin gitignore")
        write(self.repo / "node_modules/pkg/index.js", "keep me")
        write(self.tree / "next-env.d.ts", "// generated")
        write(self.tree / "tsconfig.tsbuildinfo", "{}")
        (self.tree / "node_modules").symlink_to(self.repo / "node_modules")
        self.remove(ok=True)
        self.assertFalse(self.tree.exists())
        self.assertEqual((self.repo / "node_modules/pkg/index.js").read_text(), "keep me")

    def test_symlink_generated_files_and_external_node_modules_blocked(self):
        write(self.tree / ".gitignore", "node_modules\nnext-env.d.ts\ntsconfig.tsbuildinfo\n")
        git(self.tree, "add", ".gitignore")
        git(self.tree, "commit", "-qm", "admin gitignore")
        external = self.base / "other_node_modules"
        external.mkdir()
        (self.tree / "node_modules").symlink_to(external)
        self.remove("--force")
        (self.tree / "node_modules").unlink()
        (self.tree / "next-env.d.ts").symlink_to(self.tree / "GUIDE.md")
        self.remove("--force")
        (self.tree / "next-env.d.ts").unlink()
        write(self.tree / "sub/next-env.d.ts", "nested")
        self.remove("--force")
        self.assertTrue((self.tree / "sub/next-env.d.ts").exists())


class Gate(Sandbox):
    def setUp(self):
        super().setUp()
        self.setup_git()

    def gate(self, action, *options, ok=True):
        return self.command(self.scripts / "gate.py", action, "api", self.tree, *options, ok=ok)

    def test_local_push_only_exact_version(self):
        self.gate("push", ok=False)
        git(self.tree, "tag", "topic")
        self.gate("run", "all")
        self.gate("check")
        self.gate("push")
        sha = git(self.tree, "rev-parse", "HEAD")
        self.assertEqual(git(self.remote, "rev-parse", "topic"), sha)
        git(self.tree, "commit", "--allow-empty", "-qm", "changed")
        self.gate("push", ok=False)
        self.assertEqual(git(self.remote, "rev-parse", "topic"), sha)

    def test_invalid_or_failed_rerun_revokes_old_pass(self):
        for option in ("broken", "empty", "zero", "changed"):
            self.gate("run")
            self.gate("run", option, ok=False)
            (self.tree / "dirty").unlink(missing_ok=True)
            self.gate("check", ok=False)

    def test_missing_phase_or_changed_script(self):
        self.entry["testPhases"].append("other")
        self.save()
        self.gate("run", ok=False)
        self.entry["testPhases"].pop()
        self.save()
        self.gate("run")
        write(self.runner, "#!/bin/sh\nexit 0\n", True)
        self.gate("check", ok=False)

    def test_untracked_staged_and_branch_switch(self):
        self.gate("run")
        write(self.tree / "new", "pending")
        self.gate("check", ok=False)
        git(self.tree, "add", "new")
        self.gate("check", ok=False)
        git(self.tree, "restore", "--staged", "new")
        (self.tree / "new").unlink()
        git(self.tree, "switch", "-qc", "other")
        self.gate("check", ok=False)

    def test_wrong_repository_or_push_target(self):
        self.gate("run")
        git(self.tree, "remote", "set-url", "--push", "origin", self.base / "other.git")
        self.gate("check", ok=False)
        self.entry["mode"] = "reference"
        self.save()
        self.gate("run", ok=False)

    def test_push_target_debug_branch_and_rejections(self):
        self.config["branchPolicy"] = {"style": "kebab-case", "quickDeployPrefix": "debug/"}
        self.save()
        self.gate("run")
        sha = git(self.tree, "rev-parse", "HEAD")
        self.gate("check", "--target", "debug/fast-check", ok=False)
        self.gate("run", "--target", "debug/fast-check", ok=False)
        for bad in ("", "-bad", "main", "master", "feat/fast", "debug/", "debug/BadCase",
                    "debug/a/b", "debug/foo_bar", "debug/foo-", "other-branch"):
            self.gate("push", "--target", bad, ok=False)
        self.gate("push", "--target", "debug/fast-check")
        self.assertEqual(git(self.remote, "rev-parse", "debug/fast-check"), sha)
        self.command(self.scripts / "gate.py", "push", "--target", "debug/fast-two", "api", self.tree)
        self.assertEqual(git(self.remote, "rev-parse", "debug/fast-two"), sha)
        self.gate("push", "--target", "topic")
        self.assertEqual(git(self.remote, "rev-parse", "topic"), sha)
        self.config.pop("branchPolicy")
        self.save()
        self.gate("push", "--target", "debug/no-policy", ok=False)
        self.config["branchPolicy"] = {"style": "kebab-case", "quickDeployPrefix": "debug/"}
        self.save()
        write(self.tree / "dirty", "pending")
        self.gate("push", "--target", "debug/dirty-tree", ok=False)

    def test_task_gate_base_compatibility_and_run_drift(self):
        git(self.tree, "commit", "--allow-empty", "-qm", "topic work")
        sha = git(self.tree, "rev-parse", "HEAD")
        base = git(self.tree, "rev-parse", "refs/remotes/origin/main")

        # gate run 入口基线不一致或运行期间远端基线漂移均拒绝
        bad_env = dict(WF_GATE_TASK="TASK-1", WF_GATE_BRANCH="topic", WF_GATE_BASE="0" * 40, WF_GATE_SHA=sha)
        self.command(self.scripts / "gate.py", "run", "api", self.tree, ok=False, **bad_env)

        drift_runner = self.runner.read_text()
        write(self.runner, f"""#!/bin/sh
set -eu
git -C "{self.repo}" commit --allow-empty -qm "mid-run advance"
git -C "{self.repo}" push -q origin main
echo '{{"pytest":2}}' >> "$HOME_TEST_RESULTS"
""", True)
        run_env = dict(WF_GATE_TASK="TASK-1", WF_GATE_BRANCH="topic", WF_GATE_BASE=base, WF_GATE_SHA=sha)
        self.command(self.scripts / "gate.py", "run", "api", self.tree, ok=False, **run_env)
        write(self.runner, drift_runner, True)

        # 正常执行一次带任务的 gate run
        base = git(self.tree, "rev-parse", "refs/remotes/origin/main")
        run_env = dict(WF_GATE_TASK="TASK-1", WF_GATE_BRANCH="topic", WF_GATE_BASE=base, WF_GATE_SHA=sha, WF_SUMMARY="1")
        out = self.command(self.scripts / "gate.py", "run", "api", self.tree, **run_env).stdout
        proof = json.loads(out.splitlines()[-1])
        check_env = dict(WF_GATE_TASK="TASK-1", WF_GATE_BRANCH="topic", WF_GATE_TIME=proof["time"])

        # 默认分支合入无关提交（merge-base 不变）→ gate check / gate push 均放行
        git(self.repo, "commit", "--allow-empty", "-qm", "unrelated main")
        git(self.repo, "push", "-q", "origin", "main")
        self.command(self.scripts / "gate.py", "check", "api", self.tree, **check_env)
        self.command(self.scripts / "gate.py", "push", "api", self.tree, **check_env)

        # 受测提交合并进默认分支（sha 成为默认分支祖先）→ gate check 放行
        git(self.repo, "merge", "--no-ff", "-qm", "merge topic", "topic")
        git(self.repo, "push", "-q", "origin", "main")
        self.command(self.scripts / "gate.py", "check", "api", self.tree, **check_env)

        # 默认分支被强推改写历史（recorded_base 不再是默认分支祖先）→ gate check / gate push 拒绝
        git(self.repo, "reset", "--hard", base)
        git(self.repo, "commit", "--amend", "--allow-empty", "-qm", "rewritten base")
        git(self.repo, "push", "-qf", "origin", "main")
        self.command(self.scripts / "gate.py", "check", "api", self.tree, ok=False, **check_env)
        self.command(self.scripts / "gate.py", "push", "api", self.tree, ok=False, **check_env)

        # 默认分支与特性分支存在共享提交被提前合入（merge-base 变化）→ gate check 拒绝
        git(self.repo, "switch", "-qc", "side", git(self.repo, "rev-parse", "main"))
        git(self.repo, "commit", "--allow-empty", "-qm", "shared side")
        side_sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        git(self.tree, "merge", "--no-ff", "-qm", "include side", side_sha)
        new_sha = git(self.tree, "rev-parse", "HEAD")
        new_base = git(self.tree, "rev-parse", "refs/remotes/origin/main")
        run_env2 = dict(WF_GATE_TASK="TASK-2", WF_GATE_BRANCH="topic", WF_GATE_BASE=new_base, WF_GATE_SHA=new_sha, WF_SUMMARY="1")
        proof2 = json.loads(self.command(self.scripts / "gate.py", "run", "api", self.tree, **run_env2).stdout.splitlines()[-1])
        check_env2 = dict(WF_GATE_TASK="TASK-2", WF_GATE_BRANCH="topic", WF_GATE_TIME=proof2["time"])
        git(self.repo, "merge", "--ff-only", side_sha)
        git(self.repo, "push", "-q", "origin", "main")
        self.command(self.scripts / "gate.py", "check", "api", self.tree, ok=False, **check_env2)

    def test_remote_git_env_clears_devnull_while_local_git_keeps_isolation(self):
        from unittest.mock import patch
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import gate as gate_mod

        # 1. 单元测试：gate._remote_git_env 清理 /dev/null 与 NOSYSTEM=1，保留自定义配置路径；_local_git_env 保持严格隔离
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}, clear=False):
            rem_env = gate_mod._remote_git_env()
            loc_env = gate_mod._local_git_env()
        self.assertEqual(rem_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("GIT_CONFIG_GLOBAL", rem_env)
        self.assertNotIn("GIT_CONFIG_NOSYSTEM", rem_env)
        self.assertEqual(loc_env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(loc_env["GIT_CONFIG_NOSYSTEM"], "1")

        custom_cfg = self.base / "custom.gitconfig"
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(custom_cfg), "GIT_CONFIG_NOSYSTEM": "0"}, clear=False):
            rem_custom = gate_mod._remote_git_env()
            loc_custom = gate_mod._local_git_env()
        self.assertEqual(rem_custom.get("GIT_CONFIG_GLOBAL"), str(custom_cfg))
        self.assertEqual(rem_custom.get("GIT_CONFIG_NOSYSTEM"), "0")
        self.assertEqual(loc_custom["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(loc_custom["GIT_CONFIG_NOSYSTEM"], "1")

        # 2. 确定性离线端到端回归：利用 insteadOf 验证 worktree.sh(remote=True) 与 gate.py push 在父环境带 /dev/null 时仍放行全局配置
        alias_url = "https://offline-cred-check.invalid/demo.git"
        git(self.repo, "remote", "set-url", "origin", alias_url)
        self.entry["remote"] = alias_url
        self.save()

        fake_home = self.base / "fake-home"
        fake_xdg = fake_home / ".config"
        fake_xdg.mkdir(parents=True)
        instead_cfg = f'[url "{self.remote}"]\n\tinsteadOf = {alias_url}\n'
        write(fake_home / ".gitconfig", instead_cfg)

        # worktree.sh add 在父环境含 GIT_CONFIG_GLOBAL=/dev/null 与 GIT_CONFIG_NOSYSTEM=1 时，远端 ls-remote/fetch 清理之并读取 ~/.gitconfig 成功
        self.command(
            self.scripts / "worktree.sh", "add", "api", "feat-remote-env",
            HOME=str(fake_home), XDG_CONFIG_HOME=str(fake_xdg),
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
        )
        self.assertTrue((self.base / "work trees/demo/feat-remote-env").is_dir())

        # worktree.sh add 对显式传入的自定义 GIT_CONFIG_GLOBAL 文件路径不予清理
        empty_home = self.base / "empty-home"
        empty_xdg = empty_home / ".config"
        empty_xdg.mkdir(parents=True)
        write(custom_cfg, instead_cfg)
        self.command(
            self.scripts / "worktree.sh", "add", "api", "feat-custom-cfg",
            HOME=str(empty_home), XDG_CONFIG_HOME=str(empty_xdg),
            GIT_CONFIG_GLOBAL=str(custom_cfg),
        )
        self.assertTrue((self.base / "work trees/demo/feat-custom-cfg").is_dir())

        # worktree.sh 本地子命令（remote=False）仍强制 GIT_CONFIG_GLOBAL=/dev/null，不受损坏的全局配置影响
        broken_cfg = self.base / "broken.gitconfig"
        write(broken_cfg, "[broken\n")
        self.command(self.scripts / "worktree.sh", "list", "api", GIT_CONFIG_GLOBAL=str(broken_cfg))

        # gate.py run + push 在父环境带 GIT_CONFIG_GLOBAL=/dev/null 时，本地 snapshot 隔离且远端 push 读取 ~/.gitconfig 成功
        self.command(
            self.scripts / "gate.py", "run", "api", self.tree,
            force_subprocess=True,
            HOME=str(fake_home), XDG_CONFIG_HOME=str(fake_xdg),
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
        )
        self.command(
            self.scripts / "gate.py", "push", "api", self.tree,
            force_subprocess=True,
            HOME=str(fake_home), XDG_CONFIG_HOME=str(fake_xdg),
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
        )
        self.assertEqual(git(self.remote, "rev-parse", "topic"), git(self.tree, "rev-parse", "HEAD"))


class Doctor(Sandbox):
    def setUp(self):
        super().setUp()
        (self.scripts / "workflow.json").unlink(missing_ok=True)
        strip_pack_skills(self.home)
        write(self.home / "AGENTS.md", "# Home Repo\n通过 `./wf repo list` 查询仓库。\n")
        write(self.home / "README.md", "见 [入口](AGENTS.md) 和 `wf-demo`")
        write(self.home / ".agents/skills/wf-demo/SKILL.md",
              "---\nname: wf-demo\ndescription: 演示\n---\n`./scripts/worktree.sh`")
        write(self.home / ".agents/rules/core-workflow.md", "规则")
        write(self.home / "work" / self.WORK / "config/rules.md", "项目专属规则")

    def doctor(self, *args, ok=True):
        result = self.command(ROOT / "scripts/doctor.py", "--root", self.home, "--json", *args, ok=ok)
        return json.loads(result.stdout)

    def test_portable_home_and_local_clone(self):
        self.assertEqual(self.doctor("--strict")["skills"], 1)
        self.doctor("--local", ok=False)
        self.setup_git()
        self.doctor("--local", "--strict")
        (self.repo / "GUIDE.md").unlink()
        git(self.repo, "remote", "set-url", "origin", "other")
        report = self.doctor("--local", ok=False)
        self.assertEqual(len(report["errors"]), 3)

    def test_reference_without_adapter(self):
        self.config["repos"].append(dict(name="mobile-x", alias="ios", stack="Swift",
            remote="git@example.org:team/ios.git", defaultBranch="trunk",
            contextFiles=[], path=str(self.base / "iOS"), mode="reference"))
        self.save()
        self.doctor("--strict")

    def test_optional_feature_map_and_links(self):
        self.doctor("--strict")
        folder = self.home / "work" / self.WORK / "env/demo/features"
        page = folder / "search/import.md"
        write(page, "[索引](../README.md)")
        self.assertIn("缺少功能验证地图索引", str(self.doctor(ok=False)["errors"]))
        write(folder / "README.md", "[导入](search/import.md)")
        self.doctor("--strict")
        write(page, "[失效](missing.md)")
        self.assertIn("missing.md", str(self.doctor(ok=False)["errors"]))
        page.unlink()
        self.assertIn("search/import.md", str(self.doctor(ok=False)["errors"]))

    def test_feature_map_from_old_project(self):
        write(self.home / "work" / self.WORK / "env/old-project/features/README.md", "旧项目")
        self.assertIn("old-project", str(self.doctor("--strict", ok=False)["warnings"]))

    def test_broken_skill_metadata_links_and_hook(self):
        write(self.home / ".agents/skills/wf-demo/SKILL.md", "---\nname: old\n---\n`wf-missing`")
        write(self.home / "README.md", "[丢失](nothing.md) 和 `./scripts/missing.sh`")
        write(self.home / ".agents/hooks.json", '{"x":{"Stop":[{"command":"../scripts/lost"}]}}')
        errors = str(self.doctor(ok=False)["errors"])
        for cause in ("name", "wf-missing", "nothing.md", "missing.sh", "Stop"):
            self.assertIn(cause, errors)

    def test_project_drift_and_unscoped_logs(self):
        self.config["repos"].append(dict(self.entry, name="service2", contextFiles=["../file"]))
        self.save()
        write(self.runner.parents[1] / "config/logs.md", "`service:example status:error`")
        errors = str(self.doctor(ok=False)["errors"])
        for cause in ("冲突", "重复", "contextFiles", "logs.md", "test.sh"):
            self.assertIn(cause, errors)

    def test_old_project_and_absolute_home(self):
        write(self.home / "work" / self.WORK / "env/old-product/local/run.sh", "HOME=" + "/" + "home" + "/olduser/project")
        self.assertEqual(len(self.doctor()["warnings"]), 2)
        self.doctor("--strict", ok=False)

    def test_mismatched_log_environment_and_missing_helper(self):
        write(self.runner.parents[1] / "config/logs.md",
              "| 发布 | `qa` | 30m | `service:demo env:prod` |\n")
        write(self.runner, '#!/bin/sh\npython3 "$HERE/missing.py"\n', True)
        errors = str(self.doctor(ok=False)["errors"])
        self.assertIn("qa", errors)
        self.assertIn("missing.py", errors)

    def test_dynamic_work_discovery_without_hardcoded_default(self):
        shutil.move(str(self.home / "work" / self.WORK), str(self.home / "work/acme"))
        write(self.home / "work/acme/config/work.json",
              '{"name":"acme","schema":1,"rev":1,"status":"active","repos":["api"]}\n')
        self.doctor("--strict")
        write(self.home / "work/beta/config/work.json",
              '{"name":"beta","schema":1,"rev":1,"status":"active","repos":["api"]}\n')
        shutil.copy2(self.home / "work/acme/config/repos.json", self.home / "work/beta/config/repos.json")
        res = subprocess.run([sys.executable, str(ROOT / "scripts/doctor.py"), "--root", str(self.home), "--json"],
                             capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("WF_WORK", res.stderr)
        env = {**os.environ, "WF_WORK": "acme"}
        ok_res = subprocess.run([sys.executable, str(ROOT / "scripts/doctor.py"), "--root", str(self.home), "--json", "--strict"],
                                capture_output=True, text=True, env=env)
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

    def test_required_commands_are_scoped_to_workflow(self):
        self.config["workflowCommands"] = {"wf-demo": ["scripts/gate.py run", "scripts/gate.py push"]}
        self.save()
        skill = self.home / ".agents/skills/wf-demo/SKILL.md"
        write(self.home / "README.md", "`./scripts/gate.py push`")
        write(skill, skill.read_text() + "\n`./scripts/gate.py run`\n"
              "<!-- ./scripts/gate.py push -->\n`./scripts/gate.py push-extra`")
        errors = self.doctor(ok=False)["errors"]
        self.assertEqual(len(errors), 1)
        self.assertIn("gate.py push", errors[0])
        write(skill, skill.read_text() + "\n`./scripts/gate.py push api path`")
        self.doctor("--strict")

    def test_invalid_command_map(self):
        for invalid in (["wf-demo"], {"wf-demo": []}, {"wf-demo": "run"}, {"wf-unknown": ["run"]}):
            self.config["workflowCommands"] = invalid
            self.save()
            self.assertIn("workflowCommands", str(self.doctor(ok=False)["errors"]))

    def test_broken_manifest(self):
        write(self.home / "work" / self.WORK / "config/repos.json", "{broken")
        self.doctor(ok=False)

    def test_verification_skills_checks(self):
        vdir = self.home / "work" / self.WORK / "env/demo/verification"
        write(vdir / "README.md", "# 验证索引\n- [demo-feat](demo-feat/SKILL.md)\n")
        write(vdir / "demo-feat/SKILL.md", "# Demo\n关联 CASE-0123456789ab@1\n")
        write(self.home / "work" / self.WORK / "cases/CASE-0123456789ab.md",
              '---\n{"id":"CASE-0123456789ab","versions":[{"version":1}]}\n---\nbody\n')
        self.doctor("--strict")
        write(vdir / "demo-feat/SKILL.md", "# Demo\n关联 CASE-0123456789ab@2\n")
        self.assertIn("未发布", str(self.doctor(ok=False)["errors"]))
        write(vdir / "demo-feat/SKILL.md", "# Demo\n关联 CASE-0123456789ab@1\n")
        write(self.home / "work" / self.WORK / "env/demo/features/README.md", "# Features\n")
        write(self.home / "work" / self.WORK / "env/demo/features/demo-feat.md", "# Conflict\n")
        self.assertIn("同名冲突", str(self.doctor(ok=False)["errors"]))

    def test_live_workspace(self):
        listed = json.loads(self.command(ROOT / "wf", "work", "list").stdout)
        self.assertFalse(listed["warnings"])
        active = [w["name"] for w in listed["result"] if w["status"] == "active"]
        for name in active:
            with self.subTest(work=name):
                self.command(ROOT / "scripts/doctor.py", "--strict", WF_WORK=name)


class UnifiedGate(Sandbox):
    def test_wf_runs_and_checks_real_gate_in_registered_tree(self):
        self.setup_git()
        shutil.copy2(ROOT / "wf", self.home)
        work = self.home / "work" / self.WORK / "config/work.json"
        write(work, json.dumps(dict(schema=1, name=self.WORK, status="active", rev=1, repos=["api"])))
        created = json.loads(
            self.command(self.home / "wf", "task", "create", "--title", "测试", "--repo", "api", "--branch", "topic").stdout
        )["result"]
        bid = json.loads(
            self.command(self.home / "wf", "context", "--task", created["id"], "--tree", self.tree).stdout
        )["result"]["review_target"]["binding_id"]
        for action in ("run", "check", "push"):
            args = ["--review", "pass", "--reviewer", "host:rev-a", "--review-of", bid] if action == "run" else []
            response = self.command(self.home / "wf", "gate", action, "api", self.tree, *args)
            proof = json.loads(response.stdout)["result"]
            self.assertEqual(proof["sha"], git(self.tree, "rev-parse", "HEAD"))
            self.assertEqual(proof["passed"], {"pytest": 2})
        write(self.tree / "changed", "dirty")
        response = self.command(self.home / "wf", "gate", "check", "api", self.tree, ok=False)
        self.assertEqual(json.loads(response.stdout)["error"]["code"], "INCOMPLETE")
        self.assertEqual(json.loads(response.stdout)["error"]["details"]["reason"], "WORKTREE_DIRTY")

    def test_gate_push_target_validation_diagnostics(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from workflow.diagnostics import explain

        # 1. 跨分支推送未命中 quickDeployPrefix（含已配置前缀、未配置前缀、以及敏感词前缀脱敏）
        msg, details = explain("跨分支推送仅允许 quick-deploy/ 前缀，当前目标：feat/other")
        self.assertEqual(details["reason"], "PUSH_TARGET_PREFIX_FORBIDDEN")
        self.assertEqual(details["allowed_prefix"], "quick-deploy/")
        self.assertIn("quick-deploy/", msg)

        msg_none, details_none = explain("跨分支推送仅允许 <未配置> 前缀，当前目标：feat/other")
        self.assertEqual(details_none["reason"], "PUSH_TARGET_PREFIX_FORBIDDEN")
        self.assertIsNone(details_none["allowed_prefix"])
        self.assertIn("quickDeployPrefix", msg_none)

        msg_sec, details_sec = explain("跨分支推送仅允许 secret_token/ 前缀，当前目标：feat/other")
        self.assertEqual(details_sec["reason"], "PUSH_TARGET_PREFIX_FORBIDDEN")
        self.assertNotIn("allowed_prefix", details_sec)
        self.assertNotIn("secret_token", msg_sec)

        # 2. 目标分支不符合 <prefix><kebab-case> 命名规范
        msg_fmt, details_fmt = explain("目标分支 quick-deploy/Bad_Name 不符合 quick-deploy/<kebab-case> 命名规范")
        self.assertEqual(details_fmt["reason"], "PUSH_TARGET_INVALID_FORMAT")
        self.assertEqual(details_fmt["expected_format"], "quick-deploy/<kebab-case>")
        self.assertIn("quick-deploy/<kebab-case>", msg_fmt)

        # 3. 无效目标分支名（带详情与不带详情）
        for raw in ("无效目标分支名", "无效目标分支名：bad..branch"):
            msg_inv, details_inv = explain(raw)
            self.assertEqual(details_inv["reason"], "PUSH_TARGET_INVALID")
            self.assertIn("无效目标分支名", msg_inv)

        # 4. 端到端通过 wf gate push 验证不再回落成黑盒 TOOL_FAILED
        self.config["branchPolicy"] = {"quickDeployPrefix": "quick-deploy/"}
        self.save()
        self.setup_git()
        shutil.copy2(ROOT / "wf", self.home)
        work = self.home / "work" / self.WORK / "config/work.json"
        write(work, json.dumps(dict(schema=1, name=self.WORK, status="active", rev=1, repos=["api"])))
        created = json.loads(
            self.command(self.home / "wf", "task", "create", "--title", "推送校验", "--repo", "api", "--branch", "topic").stdout
        )["result"]
        bid = json.loads(
            self.command(self.home / "wf", "context", "--task", created["id"], "--tree", self.tree).stdout
        )["result"]["review_target"]["binding_id"]
        self.command(
            self.home / "wf", "gate", "run", "api", self.tree,
            "--review", "pass", "--reviewer", "host:rev-a", "--review-of", bid,
        )
        for target_branch, expected_reason in (
            ("feat/other", "PUSH_TARGET_PREFIX_FORBIDDEN"),
            ("quick-deploy/Bad_Name", "PUSH_TARGET_INVALID_FORMAT"),
            ("bad..branch", "PUSH_TARGET_INVALID"),
        ):
            resp = self.command(
                self.home / "wf", "gate", "push", "api", self.tree, "--target", target_branch, ok=False
            )
            err = json.loads(resp.stdout)["error"]
            self.assertEqual(err["details"]["reason"], expected_reason, (target_branch, err))
            self.assertNotIn("未识别到可安全返回的诊断信息", err["message"])
