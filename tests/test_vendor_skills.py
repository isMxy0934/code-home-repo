"""验证 packs/<pack>/vendor-skills.json 契约（含 subpaths 多路径校验）、doctor 体检语义与 sync_vendor_skills.py 安全安装/更新。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sync_vendor_skills as svs  # noqa: E402
import vendor_skills as vs  # noqa: E402


def _make_git_repo(path, files):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-qb", "main"], check=True, env=env)
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", "commit", "-qm", "init"],
        check=True, env=env,
    )
    return path


class VendorSkillsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for rel in ("AGENTS.md", "README.md", "wf"):
            shutil.copy2(ROOT / rel, self.root / rel)
        for folder in (".agents", "docs", "packs", "scripts", "site"):
            shutil.copytree(ROOT / folder, self.root / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        # 若存在 packs/media，创建最小无仓 media Work（demo-media）供 doctor --local --strict 验证
        if (ROOT / "packs/media/workflow.json").is_file():
            cfg = self.root / "work/demo-media/config"
            cfg.mkdir(parents=True)
            (cfg / "work.json").write_text(json.dumps({
                "schema": 1, "name": "demo-media", "rev": 1, "repos": [], "status": "active", "pack": "media",
            }), encoding="utf-8")
            (cfg / "rules.md").write_text("# demo-media rules\n", encoding="utf-8")
            (self.root / "work/demo-media/env").mkdir(parents=True)

    def _run_doctor(self, *extra, work="demo-media"):
        env = dict(os.environ, WF_WORK=work, GIT_CONFIG_GLOBAL="/dev/null")
        return subprocess.run(
            [sys.executable, "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json", *extra],
            capture_output=True, text=True, env=env,
        )

    def _run_sync(self, *extra):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        return subprocess.run(
            [sys.executable, "-B", str(self.root / "scripts/sync_vendor_skills.py"), "--root", str(self.root), *extra],
            capture_output=True, text=True, env=env,
        )

    def test_builtin_pack_manifests_valid_and_strict_schema_rejects_bad_entries(self):
        found = dict(vs.discover_pack_manifests(self.root))
        self.assertIn("coding", found)
        coding_entries = vs.load_manifest(found["coding"], self.root)
        self.assertEqual([e["id"] for e in coding_entries], ["mattpocock-skills", "cursor-pstack", "jstack-ui-diff"])
        self.assertEqual(len(coding_entries[0]["subpaths"]), 3)
        self.assertEqual(len(coding_entries[1]["subpaths"]), 3)
        self.assertEqual(coding_entries[2]["subpaths"], ["skills/ui-diff"])
        if (ROOT / "packs/media/workflow.json").is_file():
            self.assertIn("media", found)
            media_entries = vs.load_manifest(found["media"], self.root)
            self.assertEqual([e["id"] for e in media_entries], ["humanizer-zh", "baoyu-skills"])
            self.assertIsNone(media_entries[0]["subpaths"])
            self.assertEqual(len(media_entries[1]["subpaths"]), 10)
            self.assertIn("skills/baoyu-cover-image", media_entries[1]["subpaths"])
            self.assertIn("skills/baoyu-url-to-markdown", media_entries[1]["subpaths"])
            self.assertIn("skills/baoyu-youtube-transcript", media_entries[1]["subpaths"])
            self.assertIn("skills/baoyu-podcast-summary", media_entries[1]["subpaths"])
            self.assertFalse(any("danger" in sp or "post-to" in sp or "release-skills" in sp for sp in media_entries[1]["subpaths"]))

        bad_cases = [
            {"schema": True, "skills": []},
            {"schema": 2, "skills": []},
            {"schema": 1, "skills": [], "extra": 1},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "http://github.com/org/repo", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://user:pass@github.com/org/repo", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo?", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            # 旧单字符串 subpath 字段不再允许
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpath": "pstack", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            # subpaths 为空、非数组、含非法段/通配符/控制字符、重复或父子重叠均拒绝
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": [], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": "pstack", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["--no-cone"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["a/*/b"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["a/\nb"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": [".git"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["foo/.git/bar"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["a/b", "a/b"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "subpaths": ["pstack", "pstack/skills/tdd"], "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "path": ".local/vendor-skills/other", "purpose": "x", "optional": True},
            ]},
            {"schema": 1, "skills": [
                {"id": "demo", "repo": "https://github.com/org/repo", "path": ".local/vendor-skills/demo", "purpose": "x", "optional": True},
                {"id": "demo", "repo": "https://github.com/org/repo2", "path": ".local/vendor-skills/demo", "purpose": "y", "optional": True},
            ]},
        ]
        bad_file = self.root / "packs/coding/vendor-skills.json"
        for payload in bad_cases:
            bad_file.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError, msg=f"应拒绝非法清单：{payload}"):
                vs.load_manifest(bad_file, self.root)

    def test_per_subpath_check_rejects_partial_installation(self):
        entry = vs.load_manifest(self.root / "packs/coding/vendor-skills.json", self.root)[1]
        base = self.root / entry["path"]
        # 只创建 3 条 subpath 中的前 2 条，缺失第 3 条必须判定 invalid
        for sp in entry["subpaths"][:2]:
            d = base / sp
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text("---\nname: ok\ndescription: ok\n---\n", encoding="utf-8")
        partial = vs.check_installed(self.root, entry)
        self.assertEqual(partial["status"], "invalid")
        self.assertIn(entry["subpaths"][2], partial["reason"])

        # 补齐第 3 条但缺 SKILL.md 仍判定 invalid
        d3 = base / entry["subpaths"][2]
        d3.mkdir(parents=True)
        (d3 / "README.md").write_text("no skill\n", encoding="utf-8")
        no_skill = vs.check_installed(self.root, entry)
        self.assertEqual(no_skill["status"], "invalid")
        self.assertIn("SKILL.md", no_skill["reason"])

        # 补齐全部 3 条 SKILL.md 后判定 installed 且计数等于 3
        (d3 / "SKILL.md").write_text("---\nname: ok3\ndescription: ok\n---\n", encoding="utf-8")
        ok = vs.check_installed(self.root, entry)
        self.assertEqual(ok["status"], "installed")
        self.assertEqual(ok["skill_count"], 3)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_doctor_local_strict_allows_missing_optional_but_blocks_required_broken_or_symlink(self):
        # 1. 无 .local/vendor-skills/ 时，optional: true 缺失不进 warnings，--local --strict 仍返回 0
        p = self._run_doctor("--local", "--strict")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        report = json.loads(p.stdout)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])
        self.assertEqual([x["id"] for x in report["vendor_skills"]["missing_optional"]], ["humanizer-zh", "baoyu-skills"])

        # 2. 已安装目录存在但缺少 SKILL.md（损坏安装）必须报错
        broken = self.root / ".local/vendor-skills/humanizer-zh"
        broken.mkdir(parents=True)
        (broken / "README.md").write_text("no skill\n", encoding="utf-8")
        p_bad = self._run_doctor("--local")
        self.assertNotEqual(p_bad.returncode, 0)
        self.assertTrue(any("humanizer-zh" in err for err in json.loads(p_bad.stdout)["errors"]))

        # 3. 补齐正常 SKILL.md 后识别为 installed
        (broken / "SKILL.md").write_text("---\nname: humanizer-zh\ndescription: test\n---\n", encoding="utf-8")
        p_ok = self._run_doctor("--local", "--strict")
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout)
        rep_ok = json.loads(p_ok.stdout)
        self.assertEqual([x["id"] for x in rep_ok["vendor_skills"]["installed"]], ["humanizer-zh"])
        self.assertEqual([x["id"] for x in rep_ok["vendor_skills"]["missing_optional"]], ["baoyu-skills"])

        # 4. 软链接必须报错阻断
        outside = self.root / "tmp_outside_skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text("x", encoding="utf-8")
        (self.root / ".local/vendor-skills/baoyu-skills").symlink_to(outside)
        p_sym = self._run_doctor("--local")
        self.assertNotEqual(p_sym.returncode, 0)
        self.assertTrue(any("软链接" in err for err in json.loads(p_sym.stdout)["errors"]))
        (self.root / ".local/vendor-skills/baoyu-skills").unlink()

        # 5. optional: false 缺失必须报错
        mf = self.root / "packs/media/vendor-skills.json"
        data = json.loads(mf.read_text(encoding="utf-8"))
        data["skills"][1]["optional"] = False
        mf.write_text(json.dumps(data), encoding="utf-8")
        p_req = self._run_doctor("--local")
        self.assertNotEqual(p_req.returncode, 0)
        self.assertTrue(any("缺少必需第三方 Skill baoyu-skills" in err for err in json.loads(p_req.stdout)["errors"]))

        # 6. 离线校验必须在无仓 Work 早返回前捕获非法 packs/coding/vendor-skills.json
        (self.root / "packs/coding/vendor-skills.json").write_text('{"schema": 99, "skills": []}', encoding="utf-8")
        p_off = self._run_doctor()
        self.assertNotEqual(p_off.returncode, 0)
        self.assertTrue(any("packs/coding/vendor-skills.json" in err for err in json.loads(p_off.stdout)["errors"]))

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_sync_cli_dry_run_validation_and_atomic_install_update_with_mock_git(self):
        # CLI 互斥、空串、不存在 --pack 与未知 --only 校验
        self.assertEqual(self._run_sync("--dry-run").returncode, 2)
        self.assertEqual(self._run_sync("--pack", "", "--work", "demo-media", "--dry-run").returncode, 2)
        self.assertEqual(self._run_sync("--pack", "media", "--work", "demo-media", "--dry-run").returncode, 2)
        self.assertEqual(self._run_sync("--pack", "nonexistent", "--dry-run").returncode, 2)
        self.assertEqual(self._run_sync("--pack", "media", "--only", "unknown-id", "--dry-run").returncode, 2)
        self.assertEqual(self._run_sync("--pack", "../bad", "--dry-run").returncode, 2)

        # --work 与 --pack --dry-run 输出包含安全 git 参数与全部 subpaths
        p_work_dry = self._run_sync("--work", "demo-media", "--dry-run")
        self.assertEqual(p_work_dry.returncode, 0, p_work_dry.stdout)
        self.assertEqual(json.loads(p_work_dry.stdout)["pack"], "media")

        p_dry = self._run_sync("--pack", "coding", "--only", "cursor-pstack", "--dry-run")
        self.assertEqual(p_dry.returncode, 0, p_dry.stdout)
        dry_data = json.loads(p_dry.stdout)
        cmds = dry_data["items"][0]["commands"]
        self.assertIn("core.symlinks=false", cmds[0])
        self.assertIn("protocol.file.allow=never", cmds[0])
        self.assertIn("--", cmds[0])
        self.assertEqual(
            cmds[1][-5:],
            ["--cone", "--", "pstack/skills/tdd", "pstack/skills/blast-radius", "pstack/skills/in-your-own-words"],
        )

        # 模拟本地上游仓库，验证原子安装、跳过、--update 保护与成功更新
        upstream = _make_git_repo(self.root / "upstream_demo", {
            "SKILL.md": "---\nname: humanizer-zh\ndescription: v1\n---\n",
        })
        entry = vs.load_manifest(self.root / "packs/media/vendor-skills.json", self.root)[0]
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")

        def make_runner(up_path, target_repo_url):
            def runner(args, *, cwd=None):
                rewritten = [str(up_path) if a == target_repo_url else a for a in args]
                if rewritten and rewritten[0] == "clone":
                    rewritten = [a for a in rewritten if a != "--filter=blob:none"]
                    return subprocess.run(
                        ["git", "-c", "core.symlinks=false", "-c", "core.hooksPath=/dev/null", *rewritten],
                        cwd=cwd, capture_output=True, text=True, env=env,
                    )
                if len(rewritten) >= 3 and rewritten[2] == "pull":
                    subprocess.run(["git", "-C", rewritten[1], "remote", "set-url", "origin", str(up_path)], check=True, env=env)
                    p_pull = subprocess.run(["git", *rewritten], cwd=cwd, capture_output=True, text=True, env=env)
                    subprocess.run(["git", "-C", rewritten[1], "remote", "set-url", "origin", target_repo_url], check=True, env=env)
                    return p_pull
                return subprocess.run(["git", *rewritten], cwd=cwd, capture_output=True, text=True, env=env)
            return runner

        local_runner = make_runner(upstream, entry["repo"])

        # 1. 正常原子安装
        installed = svs.sync_entry(self.root, entry, runner=local_runner)
        self.assertEqual(installed["action"], "installed")
        self.assertEqual(installed["skill_count"], 1)
        target = self.root / entry["path"]
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertFalse(list((self.root / ".local/vendor-skills").glob(".tmp-*")))

        # 2. 已存在默认跳过
        skipped = svs.sync_entry(self.root, entry, runner=local_runner)
        self.assertEqual(skipped["action"], "skipped")

        # 3. origin 不一致时拒绝 --update
        with self.assertRaises(ValueError):
            svs.sync_entry(self.root, entry, update=True, runner=local_runner)

        # 4. 修正 origin 为清单 repo 后，脏工作区仍拒绝 --update
        subprocess.run(["git", "-C", str(target), "remote", "set-url", "origin", entry["repo"]], check=True, env=env)
        (target / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            svs.sync_entry(self.root, entry, update=True, runner=local_runner)
        (target / "dirty.txt").unlink()

        # 5. 上游新增提交后，干净工作区 --update 成功
        (upstream / "SKILL.md").write_text("---\nname: humanizer-zh\ndescription: v2\n---\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(upstream), "add", "SKILL.md"], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", "commit", "-qm", "v2"],
            check=True, env=env,
        )
        updated = svs.sync_entry(self.root, entry, update=True, runner=local_runner)
        self.assertEqual(updated["action"], "updated")
        self.assertNotEqual(updated["before_commit"], updated["commit"])
        self.assertIn("v2", (target / "SKILL.md").read_text(encoding="utf-8"))

        # 6. .git 为普通文件（gitdir 指针）时必须拒绝 --update，且 _head_sha 不向上误读外层仓库
        shutil.rmtree(target / ".git")
        (target / ".git").write_text(f"gitdir: {upstream}/.git\n", encoding="utf-8")
        self.assertIsNone(svs._head_sha(target, runner=local_runner))
        with self.assertRaises(ValueError):
            svs.sync_entry(self.root, entry, update=True, runner=local_runner)

        # 7. 多路径 subpaths sparse-checkout 原子安装（保留附属参考文件，排除无关目录）+ --update 收敛迁移
        sub_up = _make_git_repo(self.root / "upstream_sub", {
            "pstack/skills/tdd/SKILL.md": "---\nname: tdd\ndescription: tdd\n---\n",
            "pstack/skills/blast-radius/SKILL.md": "---\nname: blast-radius\ndescription: br\n---\n",
            "pstack/skills/blast-radius/REFERENCE.md": "sibling doc\n",
            "pstack/skills/correct/SKILL.md": "---\nname: correct\ndescription: c\n---\n",
            "pstack/skills/in-your-own-words/SKILL.md": "---\nname: in-your-own-words\ndescription: i\n---\n",
            "pstack/skills/shipping/SKILL.md": "---\nname: shipping\ndescription: excluded\n---\n",
            "other/SKILL.md": "---\nname: other\ndescription: excluded\n---\n",
        })
        sub_entry = vs.load_manifest(self.root / "packs/coding/vendor-skills.json", self.root)[1]
        sub_runner = make_runner(sub_up, sub_entry["repo"])

        sub_installed = svs.sync_entry(self.root, sub_entry, runner=sub_runner)
        self.assertEqual(sub_installed["action"], "installed")
        self.assertEqual(sub_installed["skill_count"], 3)
        sub_target = self.root / sub_entry["path"]
        self.assertTrue((sub_target / "pstack/skills/tdd/SKILL.md").is_file())
        self.assertTrue((sub_target / "pstack/skills/blast-radius/REFERENCE.md").is_file(), "同目录附属参考文件必须保留")
        self.assertFalse((sub_target / "pstack/skills/shipping/SKILL.md").exists(), "未入选目录不得检出")
        self.assertFalse((sub_target / "other/SKILL.md").exists())

        # 模拟旧全量克隆（含未入选目录）通过 --update 自动收敛到最新 subpaths
        shutil.rmtree(sub_target)
        full_entry = dict(sub_entry, subpaths=None)
        svs.sync_entry(self.root, full_entry, runner=sub_runner)
        self.assertTrue((sub_target / "pstack/skills/shipping/SKILL.md").is_file())
        subprocess.run(["git", "-C", str(sub_target), "remote", "set-url", "origin", sub_entry["repo"]], check=True, env=env)
        migrated = svs.sync_entry(self.root, sub_entry, update=True, runner=sub_runner)
        self.assertEqual(migrated["action"], "updated")
        self.assertEqual(migrated["skill_count"], 3)
        self.assertFalse((sub_target / "pstack/skills/shipping/SKILL.md").exists(), "--update 应收敛移除旧全量多余目录")

        # 模拟旧窄子集 sparse 克隆（仅含 1 条 subpath，更新前 check_installed 会不满足新 3 条清单）经 --update 扩充收敛
        shutil.rmtree(sub_target)
        narrow_entry = dict(sub_entry, subpaths=["pstack/skills/tdd"])
        svs.sync_entry(self.root, narrow_entry, runner=sub_runner)
        self.assertEqual(vs.check_installed(self.root, sub_entry)["status"], "invalid")
        subprocess.run(["git", "-C", str(sub_target), "remote", "set-url", "origin", sub_entry["repo"]], check=True, env=env)
        expanded = svs.sync_entry(self.root, sub_entry, update=True, runner=sub_runner)
        self.assertEqual(expanded["action"], "updated")
        self.assertEqual(expanded["skill_count"], 3)
        self.assertTrue((sub_target / "pstack/skills/blast-radius/REFERENCE.md").is_file())

        # 反向迁移：清单移除 subpaths 恢复全量时，--update 执行 sparse-checkout disable
        reverted = svs.sync_entry(self.root, full_entry, update=True, runner=sub_runner)
        self.assertEqual(reverted["action"], "updated")
        self.assertTrue((sub_target / "pstack/skills/shipping/SKILL.md").is_file())

        # 8. 模拟安装后缺少 SKILL.md 时原子清理临时目录且不创建目标目录
        shutil.rmtree(target)
        empty_up = _make_git_repo(self.root / "upstream_empty", {"README.md": "empty\n"})
        bad_runner = make_runner(empty_up, entry["repo"])
        with self.assertRaises(RuntimeError):
            svs.sync_entry(self.root, entry, runner=bad_runner)
        self.assertFalse(target.exists())
        self.assertFalse(list((self.root / ".local/vendor-skills").glob(".tmp-*")))


if __name__ == "__main__":
    unittest.main()
