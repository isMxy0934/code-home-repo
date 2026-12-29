"""验证 CLI `resource add`（面向已有 Work 追加普通目录 kind=dir）的全部契约、双清单兼容、防提权与回滚护栏。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from _fast_cli import run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow import core, workspace as ws_mod  # noqa: E402
from workflow.workspace import Workspace  # noqa: E402


def git(path, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", *args],
        text=True, env=env,
    ).strip()


class ResourceAddTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "clean-home"
        self.root.mkdir()
        for item in ("AGENTS.md", "README.md", ".gitignore", "wf", ".agents", "docs", "examples", "packs", "scripts", "site"):
            src = ROOT / item
            if src.is_dir():
                shutil.copytree(src, self.root / item, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(src, self.root / item)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        self.env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def run_wf(self, *args, payload=None, code=0, env=None):
        p = run_wf(
            self.root, args, payload=payload, cwd=self.root,
            env=dict(self.env, **(env or {})), timeout=20,
        )
        self.assertEqual(p.returncode, code, (args, p.stdout[:1500], p.stderr))
        self.assertEqual(p.stderr, "")
        obj = json.loads(p.stdout)
        self.assertEqual(obj["ok"], code == 0)
        return obj

    def _make_git_repo(self, path, remote_path, *, branch="main", files=None):
        path.mkdir(parents=True, exist_ok=True)
        git(self.base, "init", "-q", "--bare", "-b", branch, remote_path)
        git(self.base, "init", "-q", "-b", branch, path)
        for fname, body in (files or {"README.md": "# Repo\n"}).items():
            (path / fname).write_text(body, encoding="utf-8")
        git(path, "add", ".")
        git(path, "commit", "-qm", "init")
        git(path, "remote", "add", "origin", str(remote_path))
        git(path, "push", "-q", "origin", branch)
        git(path, "remote", "set-head", "origin", "-a")

    def test_issue_1_general_pack_dry_run_and_add_preserves_existing_data(self):
        first_dir = self.base / "notes-first"
        second_dir = self.base / "notes-second"
        first_dir.mkdir()
        second_dir.mkdir()
        (first_dir / "keep.txt").write_text("first-content\n", encoding="utf-8")
        (second_dir / "ref.txt").write_text("second-content\n", encoding="utf-8")

        inited = self.run_wf("init", "study", "--pack", "general", "--dir-path", f"first={first_dir}")
        self.assertEqual(inited["work"], "study")

        rules_file = self.root / "work/study/config/rules.md"
        rules_file.write_text("# Study Rules\n- Keep original rules intact.\n", encoding="utf-8")
        rules_before = rules_file.read_text(encoding="utf-8")
        task_id = self.run_wf("--work", "study", "task", "create", "--title", "既有任务")["result"]["id"]

        work_json_path = self.root / "work/study/config/work.json"
        res_json_path = self.root / "work/study/config/resources.json"
        work_before = work_json_path.read_text(encoding="utf-8")
        res_before = res_json_path.read_text(encoding="utf-8")

        # 1. --dry-run 仅预览，不写任何文件
        preview = self.run_wf(
            "--work", "study", "resource", "add",
            "--dir-path", f"second={second_dir}", "--mode", "reference", "--rev", "1", "--dry-run",
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["result"]["rev"], 2)
        self.assertEqual(preview["result"]["previous_rev"], 1)
        self.assertEqual(preview["result"]["manifest"], "work/study/config/resources.json")
        self.assertFalse(preview["result"]["manifest_created"])
        self.assertEqual(preview["result"]["resource"], {
            "alias": "second",
            "name": "notes-second",
            "kind": "dir",
            "mode": "reference",
            "path": str(second_dir),
        })
        self.assertEqual(work_json_path.read_text(encoding="utf-8"), work_before)
        self.assertEqual(res_json_path.read_text(encoding="utf-8"), res_before)

        # 2. 正式追加，rev 1 -> 2
        added = self.run_wf(
            "--work", "study", "resource", "add",
            "--dir-path", f"second={second_dir}", "--mode", "reference", "--rev", "1",
        )
        self.assertFalse(added["dry_run"])
        self.assertEqual(added["result"]["rev"], 2)
        self.assertFalse(added["result"]["replayed"])
        self.assertEqual(added["result"]["resources"], ["first", "second"])

        # 3. resource list / resolve / work show / context / doctor --local --strict 全部正常
        rlist = self.run_wf("--work", "study", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in rlist], ["first", "second"])
        self.assertEqual({r["alias"]: r["mode"] for r in rlist}, {"first": "active", "second": "reference"})
        resolved = self.run_wf("--work", "study", "resource", "resolve", "second")["result"]
        self.assertEqual(resolved["path"], str(second_dir))
        self.assertEqual(resolved["kind"], "dir")
        ctx = self.run_wf("--work", "study", "context")["result"]
        self.assertEqual([r["alias"] for r in ctx["resources"]], ["first", "second"])
        doc = self.run_wf("--work", "study", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc["project"]["errors"], [])
        self.assertEqual(doc["project"]["warnings"], [])

        # 4. 原有任务、规则、目录内文件均纹丝不动
        tshow = self.run_wf("--work", "study", "task", "show", task_id)["result"]
        self.assertEqual(tshow["title"], "既有任务")
        self.assertEqual(rules_file.read_text(encoding="utf-8"), rules_before)
        self.assertEqual((first_dir / "keep.txt").read_text(encoding="utf-8"), "first-content\n")
        self.assertEqual((second_dir / "ref.txt").read_text(encoding="utf-8"), "second-content\n")

    def test_no_repo_work_first_add_populates_or_creates_resources_json(self):
        # 场景 A：--pack general --no-repo 初始化的 Work 首次追加目录（省略 ALIAS= 自动派生）
        dir_a = self.base / "Research_Notes"
        dir_a.mkdir()
        self.run_wf("init", "gen-empty", "--pack", "general", "--no-repo")
        added_a = self.run_wf(
            "--work", "gen-empty", "resource", "add",
            "--dir-path", str(dir_a), "--mode", "active", "--rev", "1",
        )["result"]
        self.assertEqual(added_a["rev"], 2)
        self.assertEqual(added_a["resource"]["alias"], "research_notes")
        self.assertEqual(added_a["resource"]["name"], "Research_Notes")
        doc_a = self.run_wf("--work", "gen-empty", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc_a["project"]["errors"], [])
        self.assertEqual(doc_a["project"]["warnings"], [])

        # 场景 B：完全无清单文件的无仓 Work，首次追加自动新建 resources.json
        dir_b = self.base / "fresh-assets"
        dir_b.mkdir()
        self.run_wf("init", "bare-gen", "--pack", "general", "--no-repo")
        res_file = self.root / "work/bare-gen/config/resources.json"
        res_file.unlink()
        self.assertFalse(res_file.exists())

        dry = self.run_wf(
            "--work", "bare-gen", "resource", "add",
            "--dir-path", f"assets={dir_b}", "--mode", "reference", "--rev", "1", "--dry-run",
        )["result"]
        self.assertTrue(dry["manifest_created"])
        self.assertFalse(res_file.exists())

        real = self.run_wf(
            "--work", "bare-gen", "resource", "add",
            "--dir-path", f"assets={dir_b}", "--mode", "reference", "--rev", "1",
        )["result"]
        self.assertTrue(real["manifest_created"])
        self.assertTrue(res_file.is_file())
        manifest = json.loads(res_file.read_text(encoding="utf-8"))
        self.assertEqual(manifest["baseDir"], str(self.base))
        self.assertEqual([r["alias"] for r in manifest["resources"]], ["assets"])
        doc_b = self.run_wf("--work", "bare-gen", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc_b["project"]["errors"], [])
        self.assertEqual(doc_b["project"]["warnings"], [])

    def test_existing_repos_json_work_updates_in_place_without_shadowing(self):
        repo_dir = self.base / "repos" / "order-service"
        remote_dir = self.base / "remotes" / "order.git"
        self._make_git_repo(repo_dir, remote_dir, files={"README.md": "# Order\n"})

        self.run_wf("init", "legacy-code", "--ref-path", f"api={repo_dir}")
        repos_json = self.root / "work/legacy-code/config/repos.json"
        resources_json = self.root / "work/legacy-code/config/resources.json"
        self.assertTrue(repos_json.is_file())
        self.assertFalse(resources_json.exists())

        docs_dir = self.base / "design-docs"
        assets_dir = self.base / "assets"
        docs_dir.mkdir()
        assets_dir.mkdir()

        add1 = self.run_wf(
            "--work", "legacy-code", "resource", "add",
            "--dir-path", f"docs={docs_dir}", "--mode", "reference", "--rev", "1",
        )["result"]
        self.assertEqual(add1["manifest"], "work/legacy-code/config/repos.json")
        self.assertFalse(resources_json.exists())

        add2 = self.run_wf(
            "--work", "legacy-code", "resource", "add",
            "--dir-path", f"assets={assets_dir}", "--mode", "active", "--rev", "2",
        )["result"]
        self.assertEqual(add2["manifest"], "work/legacy-code/config/repos.json")
        self.assertFalse(resources_json.exists())

        # 旧 git 仓与两个新 dir 均可见且互不遮蔽
        git_only = self.run_wf("--work", "legacy-code", "repo", "list")["result"]
        self.assertEqual([r["alias"] for r in git_only], ["api"])
        all_res = self.run_wf("--work", "legacy-code", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in all_res], ["api", "docs", "assets"])
        ctx = self.run_wf("--work", "legacy-code", "context")["result"]
        self.assertEqual([r["alias"] for r in ctx["resources"]], ["api", "docs", "assets"])
        doc = self.run_wf("--work", "legacy-code", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc["project"]["errors"], [])
        self.assertEqual(doc["project"]["warnings"], [])

    def test_same_basename_different_paths_coexist_cleanly(self):
        docs_a = self.base / "a" / "docs"
        docs_b = self.base / "b" / "docs"
        docs_a.mkdir(parents=True)
        docs_b.mkdir(parents=True)

        self.run_wf("init", "twin-docs", "--pack", "general", "--dir-path", f"first={docs_a}")
        # 未指定别名时派生名 docs 撞上 first 的 name=docs，必须清晰报 CONFLICT
        dup_default = self.run_wf(
            "--work", "twin-docs", "resource", "add",
            "--dir-path", str(docs_b), "--mode", "reference", "--rev", "1", code=3,
        )
        self.assertEqual(dup_default["error"]["code"], "CONFLICT")

        # 显式指定唯一别名 second -> 自动避开 name="docs" 冲突并使用 name="second"
        added = self.run_wf(
            "--work", "twin-docs", "resource", "add",
            "--dir-path", f"second={docs_b}", "--mode", "reference", "--rev", "1",
        )["result"]
        self.assertEqual(added["resource"]["alias"], "second")
        self.assertEqual(added["resource"]["name"], "second")
        self.assertEqual(added["resource"]["path"], str(docs_b))

        rlist = self.run_wf("--work", "twin-docs", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in rlist], ["first", "second"])
        doc = self.run_wf("--work", "twin-docs", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc["project"]["errors"], [])
        self.assertEqual(doc["project"]["warnings"], [])

    def test_optimistic_lock_idempotency_and_bounded_requests(self):
        d1 = self.base / "idem-1"
        d2 = self.base / "idem-2"
        d1.mkdir()
        d2.mkdir()
        self.run_wf("init", "idem-work", "--pack", "general", "--no-repo")

        # 过期 --rev 返回 CONFLICT 并带 current_rev
        stale = self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"one={d1}", "--mode", "reference", "--rev", "99", code=3,
        )
        self.assertEqual(stale["error"]["code"], "CONFLICT")
        self.assertEqual(stale["error"]["current_rev"], 1)

        # 首次带 --key 成功
        first = self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"one={d1}", "--mode", "reference", "--rev", "1", "--key", "req-add-1",
        )["result"]
        self.assertEqual(first["rev"], 2)
        self.assertFalse(first["replayed"])

        # 同键同参重试 -> replayed=True，不重复升 rev
        replayed = self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"one={d1}", "--mode", "reference", "--rev", "1", "--key", "req-add-1",
        )["result"]
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["rev"], 2)
        self.assertEqual(replayed["resource"]["alias"], "one")

        # 同键异参（不同 mode / 不同 dir_path / 不同 rev）-> CONFLICT
        diff_mode = self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"one={d1}", "--mode", "active", "--rev", "1", "--key", "req-add-1", code=3,
        )
        self.assertEqual(diff_mode["error"]["code"], "CONFLICT")
        diff_dir = self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"two={d2}", "--mode", "reference", "--rev", "1", "--key", "req-add-1", code=3,
        )
        self.assertEqual(diff_dir["error"]["code"], "CONFLICT")

        # work show / work list / work resolve 不泄漏内部 _requests
        shown = self.run_wf("--work", "idem-work", "work", "show")["result"]
        self.assertNotIn("_requests", shown)

        # _requests 保留上限 64 条防膨胀
        wpath = self.root / "work/idem-work/config/work.json"
        wdata = json.loads(wpath.read_text(encoding="utf-8"))
        wdata["_requests"] = {f"old-{i}": {"hash": f"h{i}"} for i in range(64)}
        wpath.write_text(json.dumps(wdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.run_wf(
            "--work", "idem-work", "resource", "add",
            "--dir-path", f"two={d2}", "--mode", "active", "--rev", "2", "--key", "req-add-65",
        )
        after = json.loads(wpath.read_text(encoding="utf-8"))
        self.assertEqual(len(after["_requests"]), 64)
        self.assertNotIn("old-0", after["_requests"])

    def test_security_guardrails_and_anti_escalation(self):
        # 准备嵌套目录树与参考/主力 Git 仓
        ref_parent = self.base / "ref-tree"
        ref_mid = ref_parent / "mid"
        ref_child = ref_mid / "child"
        ref_child.mkdir(parents=True)

        git_parent = self.base / "git-tree"
        ref_git = git_parent / "ref-repo"
        ref_git_sub = ref_git / "subdir"
        self._make_git_repo(ref_git, self.base / "remotes" / "ref.git")
        ref_git_sub.mkdir()

        act_git = self.base / "act-tree" / "act-repo"
        act_git_sub = act_git / "subdir"
        self._make_git_repo(act_git, self.base / "remotes" / "act.git")
        act_git_sub.mkdir()

        self.run_wf(
            "init", "sec-work",
            "--repo-path", f"mainrepo={act_git}",
            "--ref-path", f"refrepo={ref_git}",
            "--ref-dir-path", f"refdir={ref_mid}",
        )

        # 1. 缺 --mode 必须被拒
        no_mode = self.run_wf(
            "--work", "sec-work", "resource", "add",
            "--dir-path", str(self.base / "extra"), "--rev", "1", code=2,
        )
        self.assertEqual(no_mode["error"]["code"], "INVALID_INPUT")

        # 2. 相对路径 / 不存在目录 / 普通文件 / 软链目录 / 损坏软链 / 父链软链 / '..' 全部被拒
        extra_file = self.base / "not-a-dir.txt"
        extra_file.write_text("hi\n", encoding="utf-8")
        real_ok = self.base / "real-ok"
        real_ok.mkdir()
        sym_dir = self.base / "sym-dir"
        sym_dir.symlink_to(real_ok)
        broken_sym = self.base / "broken-sym"
        broken_sym.symlink_to(self.base / "never-existed")
        sym_parent = self.base / "sym-parent"
        real_parent = self.base / "real-parent"
        (real_parent / "leaf").mkdir(parents=True)
        sym_parent.symlink_to(real_parent)

        for bad_path, expected_code in (
            ("relative/dir", "INVALID_INPUT"),
            (str(self.base / "does-not-exist"), "NOT_FOUND"),
            (str(extra_file), "INVALID_INPUT"),
            (str(sym_dir), "UNSAFE_PATH"),
            (str(broken_sym), "UNSAFE_PATH"),
            (str(sym_parent / "leaf"), "UNSAFE_PATH"),
            (f"{real_parent}/leaf/../leaf", "UNSAFE_PATH"),
        ):
            res = self.run_wf(
                "--work", "sec-work", "resource", "add",
                "--dir-path", f"bad={bad_path}", "--mode", "reference", "--rev", "1", code=2,
            )
            self.assertEqual(res["error"]["code"], expected_code, (bad_path, res))

        # 3. home-repo 根目录、祖先目录、内部子目录（work/、scripts/、.agents/）全部被拒
        for home_path in (
            self.root,
            self.base,
            self.root / "work",
            self.root / "scripts",
            self.root / ".agents",
            self.root / "work" / "sec-work",
        ):
            res = self.run_wf(
                "--work", "sec-work", "resource", "add",
                "--dir-path", f"homebad={home_path}", "--mode", "reference", "--rev", "1", code=2,
            )
            self.assertEqual(res["error"]["code"], "FORBIDDEN", (home_path, res))

        # 4. 重复别名与重复真实路径被拒
        dup_alias = self.run_wf(
            "--work", "sec-work", "resource", "add",
            "--dir-path", f"refdir={real_ok}", "--mode", "reference", "--rev", "1", code=3,
        )
        self.assertEqual(dup_alias["error"]["code"], "CONFLICT")
        dup_path = self.run_wf(
            "--work", "sec-work", "resource", "add",
            "--dir-path", f"otheralias={ref_mid}", "--mode", "reference", "--rev", "1", code=3,
        )
        self.assertEqual(dup_path["error"]["code"], "CONFLICT")

        # 5. 防提权红线：已有 reference 目录本身 / 子目录 / 父目录以 active 追加全部 FORBIDDEN
        for esc_path in (ref_mid, ref_child, ref_parent, ref_git, ref_git_sub, git_parent):
            res = self.run_wf(
                "--work", "sec-work", "resource", "add",
                "--dir-path", f"esc={esc_path}", "--mode", "active", "--rev", "1", code=2,
            )
            self.assertEqual(res["error"]["code"], "FORBIDDEN", (esc_path, res))

        # 6. 已有 active 仓内部子目录不能静默误挂
        overlap_git = self.run_wf(
            "--work", "sec-work", "resource", "add",
            "--dir-path", f"subgit={act_git_sub}", "--mode", "reference", "--rev", "1", code=3,
        )
        self.assertEqual(overlap_git["error"]["code"], "CONFLICT")

        # 7. 已归档 Work 拒绝追加（READ_ONLY）
        self.run_wf("--work", "sec-work", "work", "archive", "sec-work", "--rev", "1")
        archived = self.run_wf(
            "--work", "sec-work", "resource", "add",
            "--dir-path", f"ok={real_ok}", "--mode", "reference", "--rev", "2", code=2,
        )
        self.assertEqual(archived["error"]["code"], "READ_ONLY")

    def test_legacy_work_without_resources_key_preserves_implicit_dir_visibility(self):
        d1 = self.base / "legacy-d1"
        d2 = self.base / "legacy-d2"
        d1.mkdir()
        d2.mkdir()
        self.run_wf("init", "implicit-work", "--pack", "general", "--dir-path", f"d1={d1}")
        # 模拟老版本 work.json 未写 resources 键但清单中已有 d1
        wpath = self.root / "work/implicit-work/config/work.json"
        wdata = json.loads(wpath.read_text(encoding="utf-8"))
        wdata.pop("resources", None)
        wpath.write_text(json.dumps(wdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        added = self.run_wf(
            "--work", "implicit-work", "resource", "add",
            "--dir-path", f"d2={d2}", "--mode", "reference", "--rev", "1",
        )["result"]
        self.assertEqual(added["resources"], ["d1", "d2"])
        rlist = self.run_wf("--work", "implicit-work", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in rlist], ["d1", "d2"])
        doc = self.run_wf("--work", "implicit-work", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc["project"]["errors"], [])
        self.assertEqual(doc["project"]["warnings"], [])

    def test_dual_write_failure_rollback_and_double_failure_recovery(self):
        # 场景 A：已有清单（resources.json），第二步写 work.json 失败 -> 精确回滚原清单内容
        d1 = self.base / "rb-d1"
        d2 = self.base / "rb-d2"
        d1.mkdir()
        d2.mkdir()
        self.run_wf("init", "rb-existing", "--pack", "general", "--dir-path", f"d1={d1}")
        res_path = self.root / "work/rb-existing/config/resources.json"
        work_path = self.root / "work/rb-existing/config/work.json"
        res_before = res_path.read_text(encoding="utf-8")
        work_before = work_path.read_text(encoding="utf-8")

        with patch.object(core, "ROOT", self.root), patch.object(ws_mod, "ROOT", self.root):
            real_publish = ws_mod.publish
            calls = [0]

            def fail_on_second(path, content, before=None):
                calls[0] += 1
                if calls[0] == 2:
                    raise OSError("simulated work.json write error")
                return real_publish(path, content, before)

            args = type("Args", (), dict(dir_path=f"d2={d2}", mode="reference", rev=1, key=None, dry_run=False))()
            ws = Workspace()
            with patch.object(ws_mod, "publish", side_effect=fail_on_second):
                with self.assertRaises(core.Error) as ctx:
                    ws.add_dir_resource(args, ws.works["rb-existing"])
            self.assertEqual(ctx.exception.code, "UNAVAILABLE")
            self.assertTrue(ctx.exception.details.get("rolled_back"))
            self.assertEqual(res_path.read_text(encoding="utf-8"), res_before)
            self.assertEqual(work_path.read_text(encoding="utf-8"), work_before)

            # 回滚后可正常重试成功
            ws2 = Workspace()
            out = ws2.add_dir_resource(args, ws2.works["rb-existing"])
            self.assertEqual(out["rev"], 2)

        # 场景 B：本次新建清单（无清单 Work），第二步写 work.json 失败 -> 删除新建的 resources.json
        d3 = self.base / "rb-d3"
        d3.mkdir()
        self.run_wf("init", "rb-new", "--pack", "general", "--no-repo")
        new_res_path = self.root / "work/rb-new/config/resources.json"
        new_work_path = self.root / "work/rb-new/config/work.json"
        new_res_path.unlink()
        new_work_before = new_work_path.read_text(encoding="utf-8")

        with patch.object(core, "ROOT", self.root), patch.object(ws_mod, "ROOT", self.root):
            real_publish = ws_mod.publish
            calls = [0]

            def fail_on_second_new(path, content, before=None):
                calls[0] += 1
                if calls[0] == 2:
                    raise OSError("simulated work.json write error")
                return real_publish(path, content, before)

            args_b = type("Args", (), dict(dir_path=f"d3={d3}", mode="active", rev=1, key=None, dry_run=False))()
            ws_b = Workspace()
            with patch.object(ws_mod, "publish", side_effect=fail_on_second_new):
                with self.assertRaises(core.Error) as ctx_b:
                    ws_b.add_dir_resource(args_b, ws_b.works["rb-new"])
            self.assertEqual(ctx_b.exception.code, "UNAVAILABLE")
            self.assertTrue(ctx_b.exception.details.get("rolled_back"))
            self.assertFalse(new_res_path.exists())
            self.assertEqual(new_work_path.read_text(encoding="utf-8"), new_work_before)

            # 回滚后可正常重试成功
            ws_b2 = Workspace()
            out_b = ws_b2.add_dir_resource(args_b, ws_b2.works["rb-new"])
            self.assertEqual(out_b["rev"], 2)
            self.assertTrue(new_res_path.is_file())

        # 场景 C：第二步写 work.json 失败且回滚清单也失败 -> 返回明确结构化恢复指引，按指引可恢复同步
        d4 = self.base / "rb-d4"
        d4.mkdir()
        with patch.object(core, "ROOT", self.root), patch.object(ws_mod, "ROOT", self.root):
            real_publish = ws_mod.publish
            calls = [0]

            def fail_second_and_third(path, content, before=None):
                calls[0] += 1
                if calls[0] >= 2:
                    raise OSError("disk read-only")
                return real_publish(path, content, before)

            args_c = type("Args", (), dict(dir_path=f"d4={d4}", mode="reference", rev=2, key=None, dry_run=False))()
            ws_c = Workspace()
            with patch.object(ws_mod, "publish", side_effect=fail_second_and_third):
                with self.assertRaises(core.Error) as ctx_c:
                    ws_c.add_dir_resource(args_c, ws_c.works["rb-existing"])
            self.assertEqual(ctx_c.exception.code, "UNAVAILABLE")
            self.assertTrue(ctx_c.exception.details.get("rollback_failed"))
            self.assertIn("resource register d4 --rev 2", ctx_c.exception.details.get("recovery_cmd", ""))

        # 按结构化恢复命令执行 resource register 即可恢复同步并通过严格自检
        recovered = self.run_wf("--work", "rb-existing", "resource", "register", "d4", "--rev", "2")["result"]
        self.assertEqual(recovered["rev"], 3)
        self.assertIn("d4", recovered["resources"])
        doc = self.run_wf("--work", "rb-existing", "doctor", "--local", "--strict")["result"]
        self.assertEqual(doc["project"]["errors"], [])
        self.assertEqual(doc["project"]["warnings"], [])

    def test_worktree_parent_overlap_rejected_and_workspace_cache_refreshed(self):
        repo_dir = self.base / "wt-repo-parent" / "svc"
        self._make_git_repo(repo_dir, self.base / "remotes" / "wt-svc.git")
        wt_parent = self.base / "wt-isolated-parent"
        wt_base = wt_parent / "worktrees"
        wt_child = wt_base / "sub"
        wt_child.mkdir(parents=True)

        self.run_wf("init", "wt-check", "--ref-path", f"svc={repo_dir}", "--worktree-dir", str(wt_base))
        # worktreeBaseDir 相等、子目录及父目录全部拦截
        for bad_wt in (wt_base, wt_child, wt_parent):
            res = self.run_wf(
                "--work", "wt-check", "resource", "add",
                "--dir-path", f"badwt={bad_wt}", "--mode", "reference", "--rev", "1", code=3,
            )
            self.assertEqual(res["error"]["code"], "CONFLICT", (bad_wt, res))

        # 同 Workspace 实例复用：add_dir_resource 成功后立即刷新内存缓存（manifests / catalogs / works）
        fresh = self.base / "cache-fresh-dir"
        fresh.mkdir()
        with patch.object(core, "ROOT", self.root), patch.object(ws_mod, "ROOT", self.root):
            ws = Workspace()
            args = type("Args", (), dict(dir_path=f"fresh={fresh}", mode="reference", rev=1, key=None, dry_run=False))()
            out = ws.add_dir_resource(args, ws.works["wt-check"])
            self.assertEqual(out["rev"], 2)
            self.assertEqual(ws.works["wt-check"]["rev"], 2)
            self.assertIn("fresh", ws.works["wt-check"]["resources"])
            self.assertEqual(ws.resource("fresh", ws.works["wt-check"])["path"], str(fresh))
            self.assertIn("fresh", [r["alias"] for r in ws.resources(ws.works["wt-check"])])

    def test_legacy_work_double_failure_recovery_preserves_implicit_dirs_without_batch_auth(self):
        d1 = self.base / "reg-d1"
        d2 = self.base / "reg-d2"
        d1.mkdir()
        d2.mkdir()
        self.run_wf("init", "reg-legacy", "--pack", "general", "--dir-path", f"d1={d1}")
        # 构造老版 work.json（无 resources 字段，清单中已有隐式可见目录 d1）
        wpath = self.root / "work/reg-legacy/config/work.json"
        wdata = json.loads(wpath.read_text(encoding="utf-8"))
        wdata.pop("resources", None)
        wpath.write_text(json.dumps(wdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 双写双败时，recovery_cmd 显式列出 d1 与 d2 的分步 register 命令（不破坏 resource register 单条显式授权红线）
        with patch.object(core, "ROOT", self.root), patch.object(ws_mod, "ROOT", self.root):
            real_publish = ws_mod.publish
            calls = [0]

            def fail_after_manifest(path, content, before=None):
                calls[0] += 1
                if calls[0] >= 2:
                    raise OSError("disk read-only")
                return real_publish(path, content, before)

            args = type("Args", (), dict(dir_path=f"d2={d2}", mode="reference", rev=1, key=None, dry_run=False))()
            ws = Workspace()
            with patch.object(ws_mod, "publish", side_effect=fail_after_manifest):
                with self.assertRaises(core.Error) as ctx:
                    ws.add_dir_resource(args, ws.works["reg-legacy"])
            rec = ctx.exception.details.get("recovery_cmd", "")
            self.assertIn("resource register d1 --rev 1", rec)
            self.assertIn("resource register d2 --rev 2", rec)

        # 按恢复指引逐条 register，既遵守 resource register 单条授权红线，又完整保留 d1 与 d2 可见性
        r1 = self.run_wf("--work", "reg-legacy", "resource", "register", "d1", "--rev", "1")["result"]
        self.assertEqual(r1["resources"], ["d1"])
        r2 = self.run_wf("--work", "reg-legacy", "resource", "register", "d2", "--rev", "2")["result"]
        self.assertEqual(r2["resources"], ["d1", "d2"])
        rlist = self.run_wf("--work", "reg-legacy", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in rlist], ["d1", "d2"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS 大小写与 /System/Volumes/Data firmlink 回归")
    def test_darwin_case_insensitive_and_firmlink_cannot_bypass_guards(self):
        ref_parent = self.base / "CaseTree"
        ref_mid = ref_parent / "ReadOnlyDir"
        ref_child = ref_mid / "InnerSub"
        ref_child.mkdir(parents=True)
        other_dir = self.base / "MixedOther"
        other_dir.mkdir()

        self.run_wf("init", "mac-sec", "--pack", "general", "--ref-dir-path", f"ro={ref_mid}")

        # 1. APFS 大小写变体不能绕过 ROOT 隔离（根、内部目录、祖先目录）
        for home_variant in (
            str(self.root).upper(),
            str(self.root / "work").swapcase(),
            str(self.base).upper(),
        ):
            if not Path(home_variant).exists():
                continue
            res = self.run_wf(
                "--work", "mac-sec", "resource", "add",
                "--dir-path", f"hv={home_variant}", "--mode", "reference", "--rev", "1", code=2,
            )
            self.assertEqual(res["error"]["code"], "FORBIDDEN", (home_variant, res))

        # 2. APFS 大小写变体不能绕过 reference -> active 防提权（同路径、子目录、父目录）与判重
        for esc_variant in (str(ref_mid).upper(), str(ref_child).upper(), str(ref_parent).upper()):
            if not Path(esc_variant).exists():
                continue
            esc = self.run_wf(
                "--work", "mac-sec", "resource", "add",
                "--dir-path", f"esc={esc_variant}", "--mode", "active", "--rev", "1", code=2,
            )
            self.assertEqual(esc["error"]["code"], "FORBIDDEN", (esc_variant, esc))
        dup_case = self.run_wf(
            "--work", "mac-sec", "resource", "add",
            "--dir-path", f"dupcase={str(ref_mid).upper()}", "--mode", "reference", "--rev", "1", code=3,
        )
        self.assertEqual(dup_case["error"]["code"], "CONFLICT")

        # 3. /System/Volumes/Data firmlink 变体不能绕过 ROOT 隔离、防提权与判重
        sv_data = Path("/System/Volumes/Data")
        if sv_data.is_dir():
            for data_root in (
                sv_data,
                Path("/System/Volumes"),
                Path("/System"),
                sv_data / self.root.relative_to(self.root.anchor),
                sv_data / (self.root / "scripts").relative_to(self.root.anchor),
            ):
                if not data_root.exists():
                    continue
                res = self.run_wf(
                    "--work", "mac-sec", "resource", "add",
                    "--dir-path", f"svd={data_root}", "--mode", "reference", "--rev", "1", code=2,
                )
                self.assertEqual(res["error"]["code"], "FORBIDDEN", (data_root, res))

            sv_ref_mid = sv_data / ref_mid.relative_to(ref_mid.anchor)
            sv_ref_child = sv_data / ref_child.relative_to(ref_child.anchor)
            sv_ref_parent = sv_data / ref_parent.relative_to(ref_parent.anchor)
            if sv_ref_mid.exists():
                for esc_sv in (sv_ref_mid, sv_ref_child, sv_ref_parent):
                    esc = self.run_wf(
                        "--work", "mac-sec", "resource", "add",
                        "--dir-path", f"escsv={esc_sv}", "--mode", "active", "--rev", "1", code=2,
                    )
                    self.assertEqual(esc["error"]["code"], "FORBIDDEN", (esc_sv, esc))
                dup_sv = self.run_wf(
                    "--work", "mac-sec", "resource", "add",
                    "--dir-path", f"dupsv={sv_ref_mid}", "--mode", "reference", "--rev", "1", code=3,
                )
                self.assertEqual(dup_sv["error"]["code"], "CONFLICT")

        # 4. 合法目录以非规范大小写传入时，落盘自动规范为真实大小写路径
        other_upper = str(other_dir).upper()
        if Path(other_upper).exists():
            added = self.run_wf(
                "--work", "mac-sec", "resource", "add",
                "--dir-path", f"other={other_upper}", "--mode", "reference", "--rev", "1",
            )["result"]
            self.assertEqual(added["resource"]["path"], str(other_dir))
            self.assertEqual(added["resource"]["name"], "MixedOther")


if __name__ == "__main__":
    unittest.main()
