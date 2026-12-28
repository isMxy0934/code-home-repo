"""极简自治配置（autonomy）、上下文投影/盲审隔离、gate push 默认分支保护与 gate land 原子快进合入回归测试。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from workflow import core, packs, registry
from test_workflow_cli import CLI


class AutonomySchemaTests(unittest.TestCase):
    def setUp(self):
        packs._WF_CACHE.clear()
        self.base_coding = packs.pack_workflow("coding", root=ROOT)
        self.base_media = packs.pack_workflow("media", root=ROOT) if (ROOT / "packs/media/workflow.json").is_file() else None

    def test_default_and_valid_autonomy_parsing(self):
        self.assertEqual(self.base_coding.autonomy, registry.AutonomySpec("supervised", None, ()))
        self.assertEqual(self.base_coding.autonomy.to_payload(), {"mode": "supervised"})

        wf_sup = packs.parse_workflow_dict(
            {"schema": 1, "autonomy": {"mode": "supervised", "target_branch": None, "protected_paths": ["scripts/*"]}},
            expected_pack="coding",
            base=self.base_coding,
        )
        self.assertEqual(wf_sup.autonomy.mode, "supervised")
        self.assertIsNone(wf_sup.autonomy.target_branch)
        self.assertEqual(wf_sup.autonomy.protected_paths, ("scripts/*",))

        wf_loop = packs.parse_workflow_dict(
            {
                "schema": 1,
                "autonomy": {
                    "mode": "closed-loop",
                    "target_branch": "dev",
                    "protected_paths": ["protected/*", "protected/*", "config/*.yml"],
                },
            },
            expected_pack="coding",
            base=self.base_coding,
        )
        self.assertEqual(wf_loop.autonomy.mode, "closed-loop")
        self.assertEqual(wf_loop.autonomy.target_branch, "dev")
        self.assertEqual(wf_loop.autonomy.protected_paths, ("protected/*", "config/*.yml"))
        self.assertEqual(
            wf_loop.autonomy.to_payload(),
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["protected/*", "config/*.yml"]},
        )

    def test_work_override_does_not_deep_merge_base_autonomy(self):
        base_with_loop = packs.parse_workflow_dict(
            {
                "schema": 1,
                "autonomy": {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["a/*"]},
            },
            expected_pack="coding",
            base=self.base_coding,
        )
        # 显式配置 autonomy 须完整有效，不从 base 隐式继承 target_branch 或 protected_paths
        with self.assertRaises(core.Error) as ctx:
            packs.parse_workflow_dict(
                {"schema": 1, "autonomy": {"mode": "closed-loop"}},
                expected_pack="coding",
                base=base_with_loop,
            )
        self.assertEqual(ctx.exception.code, "INVALID_DATA")

        overridden = packs.parse_workflow_dict(
            {"schema": 1, "autonomy": {"mode": "supervised"}},
            expected_pack="coding",
            base=base_with_loop,
        )
        self.assertEqual(overridden.autonomy, registry.AutonomySpec("supervised", None, ()))

    def test_invalid_autonomy_fields_types_refs_and_paths_fail_closed(self):
        invalid_cases = [
            None,
            "supervised",
            {},
            {"mode": "auto"},
            {"mode": "supervised", "target_branch": "dev"},
            {"mode": "supervised", "extra_field": True},
            {"mode": "closed-loop", "target_branch": "dev", "max_attempts": 3},
            {"mode": "closed-loop", "target_branch": "dev", "risk_levels": ["light"]},
            {"mode": "closed-loop"},
            {"mode": "closed-loop", "target_branch": None},
            {"mode": "closed-loop", "target_branch": ""},
            {"mode": "closed-loop", "target_branch": "   "},
            {"mode": "closed-loop", "target_branch": "dev branch"},
            {"mode": "closed-loop", "target_branch": "dev..main"},
            {"mode": "closed-loop", "target_branch": "dev\0x"},
            {"mode": "closed-loop", "target_branch": "-dev"},
            {"mode": "closed-loop", "target_branch": "dev~1"},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": None},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": "scripts/*"},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": [""]},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["/abs/path"]},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["../escape"]},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["a/../b"]},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["bad\0path"]},
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": [" leading"]},
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(core.Error) as ctx:
                    packs.parse_workflow_dict({"schema": 1, "autonomy": bad}, expected_pack="coding", base=self.base_coding)
                self.assertEqual(ctx.exception.code, "INVALID_DATA")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_human_signoff_pack_rejects_closed_loop(self):
        with self.assertRaises(core.Error) as ctx:
            packs.parse_workflow_dict(
                {"schema": 1, "autonomy": {"mode": "closed-loop", "target_branch": "dev"}},
                expected_pack="media",
                base=self.base_media,
            )
        self.assertEqual(ctx.exception.code, "INVALID_DATA")
        self.assertIn("human_signoff", str(ctx.exception))

    def test_spec_cache_token_changes_with_autonomy(self):
        a = packs.parse_workflow_dict(
            {"schema": 1, "autonomy": {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["a/*"]}},
            expected_pack="coding",
            base=self.base_coding,
        )
        b = packs.parse_workflow_dict(
            {"schema": 1, "autonomy": {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["b/*"]}},
            expected_pack="coding",
            base=self.base_coding,
        )
        c = packs.parse_workflow_dict(
            {"schema": 1, "autonomy": {"mode": "closed-loop", "target_branch": "staging", "protected_paths": ["a/*"]}},
            expected_pack="coding",
            base=self.base_coding,
        )
        self.assertNotEqual(packs._spec_cache_token(self.base_coding), packs._spec_cache_token(a))
        self.assertNotEqual(packs._spec_cache_token(a), packs._spec_cache_token(b))
        self.assertNotEqual(packs._spec_cache_token(a), packs._spec_cache_token(c))


class AutonomyFlowTests(CLI):
    def _write_work_workflow(self, payload):
        wf_path = self.home / "config/workflow.json"
        wf_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _setup_closed_loop(self, *, target_branch="dev", protected_paths=("protected/*",), branch="feat-safe"):
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {
                "mode": "closed-loop",
                "target_branch": target_branch,
                "protected_paths": list(protected_paths),
            },
        })
        tree = self.gate_fixture(alias="backend", branch=branch)
        # 在 bare remote 与本地 origin 上建立 target_branch（指向初始 main 提交）
        self.git(tree, "push", "-q", "origin", f"main:refs/heads/{target_branch}")
        self.git(tree, "fetch", "-q", "origin", target_branch)
        return tree

    def _run_doctor_script(self, work_name="demo"):
        for name in ("doctor.py", "project.py", "vendor_skills.py"):
            shutil.copy2(ROOT / "scripts" / name, self.scripts)
        (self.root / "AGENTS.md").write_text("# Home\n", encoding="utf-8")
        (self.root / "README.md").write_text("# Home\n", encoding="utf-8")
        shutil.copytree(ROOT / ".agents", self.root / ".agents", dirs_exist_ok=True)
        if (ROOT / "packs/media").is_dir():
            shutil.copytree(ROOT / "packs/media", self.root / "packs/media", dirs_exist_ok=True)
        env = dict(self.env, WF_WORK=work_name)
        proc = subprocess.run(
            [sys.executable, "-B", str(self.scripts / "doctor.py"), "--root", str(self.root), "--json"],
            capture_output=True, text=True, env=env,
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_doctor_blocks_target_branch_equal_default_branch_and_media_closed_loop(self):
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "main"},
        })
        # ./wf doctor 运行期拦截
        err = self.invoke("doctor", code=2, error="INVALID_DATA")
        self.assertIn("默认分支", err["error"]["message"])
        # scripts/doctor.py 离线拦截
        rc, report = self._run_doctor_script("demo")
        self.assertNotEqual(rc, 0)
        self.assertTrue(any("autonomy.target_branch" in e and "main" in e for e in report["errors"]), report["errors"])

        # media Pack 含 human_signoff，启用 closed-loop 被 doctor 拦截
        if (ROOT / "packs/media/workflow.json").is_file():
            media_cfg = self.root / "work/media-sample/config"
            media_cfg.mkdir(parents=True, exist_ok=True)
            (media_cfg / "work.json").write_text(json.dumps({
                "schema": 1, "name": "media-sample", "pack": "media", "rev": 1, "repos": [], "status": "active",
            }), encoding="utf-8")
            (media_cfg / "workflow.json").write_text(json.dumps({
                "schema": 1,
                "autonomy": {"mode": "closed-loop", "target_branch": "draft-auto"},
            }), encoding="utf-8")
            rc_m, rep_m = self._run_doctor_script("media-sample")
            self.assertNotEqual(rc_m, 0)
            self.assertTrue(any("human_signoff" in e for e in rep_m["errors"]), rep_m["errors"])

    def test_context_projects_autonomy_and_review_view_excludes_it(self):
        # supervised 默认模式
        ctx_sup = self.call("context")
        self.assertEqual(ctx_sup["autonomy"], {"mode": "supervised"})
        tid = self.task("--branch", "feat-ctx")["id"]
        tctx_sup = self.call("context", "--task", tid)
        self.assertEqual(tctx_sup["autonomy"], {"mode": "supervised"})
        rctx_sup = self.call("context", "--task", tid, "--view", "review")
        self.assertNotIn("autonomy", rctx_sup)

        # closed-loop 模式
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["scripts/*"]},
        })
        ctx_loop = self.call("context")
        self.assertEqual(
            ctx_loop["autonomy"],
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["scripts/*"]},
        )
        tctx_loop = self.call("context", "--task", tid)
        self.assertEqual(
            tctx_loop["autonomy"],
            {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["scripts/*"]},
        )
        rctx_loop = self.call("context", "--task", tid, "--view", "review")
        self.assertNotIn("autonomy", rctx_loop)

    def test_gate_push_blocks_default_branch_in_supervised_and_closed_loop(self):
        # 1) supervised 模式下当前分支就是 main
        tree_main = self.gate_fixture(alias="backend", branch="main")
        (tree_main / "note.txt").write_text("hello\n", encoding="utf-8")
        self.git(tree_main, "add", "note.txt")
        self.git(tree_main, "commit", "-qm", "on main")
        tid = self.task("--branch", "main", title="默认分支推送测试")["id"]
        self.call("gate", "run", "backend", tree_main, *self.review_flags(tid, tree_main))
        err_main = self.invoke("gate", "push", "backend", tree_main, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err_main["error"]["details"]["reason"], "DEFAULT_BRANCH_PROTECTED")

        # 2) closed-loop 模式下即使传 --target main 同样被硬拦
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev"},
        })
        err_target = self.invoke("gate", "push", "backend", tree_main, "--task", tid, "--target", "main", code=4, error="INCOMPLETE")
        self.assertEqual(err_target["error"]["details"]["reason"], "DEFAULT_BRANCH_PROTECTED")

    def test_gate_land_happy_path_fast_forwards_origin_target_branch(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-ok")
        (tree / "app.py").write_text("print('ok')\n", encoding="utf-8")
        self.git(tree, "add", "app.py")
        self.git(tree, "commit", "-qm", "safe change")
        head_sha = self.git(tree, "rev-parse", "HEAD")

        tid = self.task("--branch", "feat-ok", title="安全闭环合入")["id"]
        self.call("gate", "run", "backend", tree, *self.review_flags(tid, tree))
        res = self.call("gate", "land", "backend", tree, "--task", tid)
        self.assertEqual(res["sha"], head_sha)
        self.assertEqual(res["target_branch"], "dev")

        remote = self.root / "backend.git"
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/dev"), head_sha)

    def test_gate_land_rejects_supervised_standard_missing_gate_or_review_and_blocked(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-guard")
        (tree / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.git(tree, "add", "app.py")
        self.git(tree, "commit", "-qm", "change")

        # 1) 缺门禁拒绝
        tid = self.task("--branch", "feat-guard", title="缺门禁测试")["id"]
        self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")

        # 2) 有门禁但缺盲审拒绝
        self.call("gate", "run", "backend", tree, "--task", tid)
        self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")

        # 3) 盲审 blocked 拒绝
        rev = self.call("task", "show", tid)["rev"]
        self.call("task", "advance", tid, "--rev", rev, *self.review_flags(tid, tree, verdict="blocked"))
        self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")

        # 4) standard 风险任务在 closed-loop 下：无 production_observation 且通过完整门禁+满额盲审时允许 gate land 并免人工 plan confirm 结单；
        #    但携带 production_observation 风险仍必须硬拒绝
        tid_obs = self.task("--branch", "feat-guard", "--risk", "production_observation", title="生产观测风险拒绝测试")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_obs, *self.review_flags(tid_obs, tree))
        self.invoke("gate", "land", "backend", tree, "--task", tid_obs, code=2, error="INVALID_STATE")

        tid_std = self.task("--branch", "feat-guard", "--level", "standard",
                            "--acceptance", "完整门禁与盲审通过即可自治合入隔离分支",
                            title="standard 自治合入测试")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_std, *self.review_flags(tid_std, tree))
        land_std = self.call("gate", "land", "backend", tree, "--task", tid_std)
        self.assertEqual(land_std["target_branch"], "dev")
        done_std = self.call("task", "complete", tid_std, "--rev", self.call("task", "show", tid_std)["rev"])
        self.assertEqual(done_std["status"], "done")

        # 5) supervised 模式拒绝（即使轻风险+门禁+盲审均通过）
        tid_sup = self.task("--branch", "feat-guard", title="监督模式拒绝测试")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_sup, *self.review_flags(tid_sup, tree))
        # 5a) 工作树变脏或新增未门禁提交时必须拒绝
        dirty = tree / "untracked.tmp"
        dirty.write_text("dirty\n", encoding="utf-8")
        err_dirty = self.invoke("gate", "land", "backend", tree, "--task", tid_sup, code=4, error="INCOMPLETE")
        self.assertEqual(err_dirty["error"]["details"]["reason"], "WORKTREE_DIRTY")
        dirty.unlink()

        self._write_work_workflow({"schema": 1, "autonomy": {"mode": "supervised"}})
        self.invoke("gate", "land", "backend", tree, "--task", tid_sup, code=2, error="INVALID_STATE")

    def test_gate_land_blocks_protected_path_plain_and_rename_old_and_new(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-prot")
        # 先在 main 和 dev 基线放一个受保护文件与普通文件，用于测重命名旧/新路径
        self.git(tree, "switch", "-q", "main")
        (tree / "protected").mkdir()
        (tree / "protected/secret.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        (tree / "safe.txt").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")
        self.git(tree, "add", ".")
        self.git(tree, "commit", "-qm", "seed files")
        self.git(tree, "push", "-q", "origin", "main", "main:refs/heads/dev")
        self.git(tree, "fetch", "-q", "origin", "main", "dev")
        self.git(tree, "branch", "-qD", "feat-prot")

        # Case A: 普通修改命中 protected_paths
        self.git(tree, "switch", "-qc", "feat-plain", "origin/dev")
        (tree / "protected/secret.txt").write_text("line1\nchanged\nline3\nline4\n", encoding="utf-8")
        self.git(tree, "add", "protected/secret.txt")
        self.git(tree, "commit", "-qm", "edit protected")
        tid_a = self.task("--branch", "feat-plain", title="普通修改受保护路径")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_a, *self.review_flags(tid_a, tree))
        err_a = self.invoke("gate", "land", "backend", tree, "--task", tid_a, code=4, error="INCOMPLETE")
        self.assertEqual(err_a["error"]["details"]["reason"], "PROTECTED_PATH")

        # Case B: 重命名前旧路径命中 protected_paths（protected/secret.txt -> moved.txt）
        self.git(tree, "switch", "-qc", "feat-ren-old", "origin/dev")
        self.git(tree, "mv", "protected/secret.txt", "moved.txt")
        self.git(tree, "commit", "-qm", "rename out of protected")
        tid_b = self.task("--branch", "feat-ren-old", title="重命名旧路径命中受保护")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_b, *self.review_flags(tid_b, tree))
        err_b = self.invoke("gate", "land", "backend", tree, "--task", tid_b, code=4, error="INCOMPLETE")
        self.assertEqual(err_b["error"]["details"]["reason"], "PROTECTED_PATH")

        # Case C: 重命名后新路径命中 protected_paths（safe.txt -> protected/moved_in.txt）
        self.git(tree, "switch", "-qc", "feat-ren-new", "origin/dev")
        self.git(tree, "mv", "safe.txt", "protected/moved_in.txt")
        self.git(tree, "commit", "-qm", "rename into protected")
        tid_c = self.task("--branch", "feat-ren-new", title="重命名新路径命中受保护")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_c, *self.review_flags(tid_c, tree))
        err_c = self.invoke("gate", "land", "backend", tree, "--task", tid_c, code=4, error="INCOMPLETE")
        self.assertEqual(err_c["error"]["details"]["reason"], "PROTECTED_PATH")

    def test_gate_land_atomically_rejects_non_fast_forward_remote_drift(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-ff")
        (tree / "feature.py").write_text("v = 1\n", encoding="utf-8")
        self.git(tree, "add", "feature.py")
        self.git(tree, "commit", "-qm", "feature commit")

        tid = self.task("--branch", "feat-ff", title="非快进原子拒绝测试")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid, *self.review_flags(tid, tree))

        # 另一 clone 抢先推送新提交到远端 dev，制造基线前移（非快进）
        peer = self.root / "peer"
        remote = self.root / "backend.git"
        subprocess.run(
            ["git", "clone", "-q", "-b", "dev", str(remote), str(peer)],
            check=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
        )
        (peer / "other.py").write_text("peer = True\n", encoding="utf-8")
        self.git(peer, "add", "other.py")
        self.git(peer, "commit", "-qm", "peer advance dev")
        self.git(peer, "push", "-q", "origin", "dev")
        peer_sha = self.git(remote, "rev-parse", "refs/heads/dev")

        # gate land 必须原子拒绝且绝不强推覆盖远端 dev
        err = self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err["error"]["details"]["reason"], "NON_FAST_FORWARD")
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/dev"), peer_sha)

    def test_gate_land_blocks_missing_target_ref_and_high_risk_path_against_target_branch(self):
        # 1) 缺少 origin/<target_branch> 拒绝
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev-missing"},
        })
        tree = self.gate_fixture(alias="backend", branch="feat-noref")
        (tree / "ok.py").write_text("x = 1\n", encoding="utf-8")
        self.git(tree, "add", "ok.py")
        self.git(tree, "commit", "-qm", "commit")
        tid = self.task("--branch", "feat-noref", title="缺少目标远端分支")["id"]
        err_ctx = self.invoke("context", "--task", tid, "--tree", tree, code=4, error="INCOMPLETE")
        self.assertEqual(err_ctx["error"]["details"]["reason"], "TARGET_BRANCH_MISSING")
        err_run = self.invoke("gate", "run", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err_run["error"]["details"]["reason"], "TARGET_BRANCH_MISSING")

        # 2) closed-loop 开放 standard / risk_paths（如 *.sql 迁移）直落隔离分支，前提是过完整门禁与满额盲审
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev"},
        })
        self.git(tree, "push", "-q", "origin", "main:refs/heads/dev")
        self.git(tree, "fetch", "-q", "origin", "dev")
        self.git(tree, "switch", "-qc", "feat-sql-auto", "origin/dev")
        (tree / "db/migrations").mkdir(parents=True)
        (tree / "db/migrations/001.sql").write_text("SELECT 1;\n", encoding="utf-8")
        self.git(tree, "add", "db/migrations/001.sql")
        self.git(tree, "commit", "-qm", "add sql migration")
        sql_sha = self.git(tree, "rev-parse", "HEAD")
        tid_risk = self.task("--branch", "feat-sql-auto", "--acceptance", "SQL 迁移经完整门禁与盲审后落入隔离分支",
                             title="隔离分支允许 standard/sql 自治合入")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_risk, *self.review_flags(tid_risk, tree))
        self.assertEqual(self.call("task", "show", tid_risk)["level"], "standard")
        land_sql = self.call("gate", "land", "backend", tree, "--task", tid_risk)
        self.assertEqual(land_sql["sha"], sql_sha)
        self.assertEqual(self.call("task", "complete", tid_risk, "--rev", self.call("task", "show", tid_risk)["rev"])["status"], "done")

    def test_gate_land_blocks_remote_rollback_reintroducing_protected_or_risk_paths(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-rb-base")
        remote = self.root / "backend.git"
        base_sha = self.git(remote, "rev-parse", "refs/heads/dev")

        # 1) 远端 dev 先推进到包含受保护文件的提交，本地 origin/dev 同步停在该前沿提交
        self.git(tree, "switch", "-q", "main")
        (tree / "protected").mkdir()
        (tree / "protected/policy.txt").write_text("strict\n", encoding="utf-8")
        self.git(tree, "add", "protected/policy.txt")
        self.git(tree, "commit", "-qm", "add protected on main and dev")
        self.git(tree, "push", "-q", "origin", "main", "main:refs/heads/dev")
        self.git(tree, "fetch", "-q", "origin", "main", "dev")
        self.git(tree, "branch", "-qD", "feat-rb-base")

        # 基于前沿提交新建只改普通文件的特性分支，门禁与盲审全通过（light）
        self.git(tree, "switch", "-qc", "feat-rb-prot", "origin/main")
        (tree / "safe.py").write_text("ok = True\n", encoding="utf-8")
        self.git(tree, "add", "safe.py")
        self.git(tree, "commit", "-qm", "safe edit after protected")
        tid_prot = self.task("--branch", "feat-rb-prot", title="远端回滚受保护路径拦截")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid_prot, *self.review_flags(tid_prot, tree))
        self.assertEqual(self.call("task", "show", tid_prot)["level"], "light")

        # 远端 dev 被回滚到 base_sha，但本地 origin/dev 仍停在旧前沿提交
        self.git(remote, "update-ref", "refs/heads/dev", base_sha)
        self.assertNotEqual(self.git(tree, "rev-parse", "refs/remotes/origin/dev"), base_sha)

        # gate land 必须基于远端真实 SHA（base_sha）做 diff，准确拦截被重新引入的受保护路径
        err_prot = self.invoke("gate", "land", "backend", tree, "--task", tid_prot, code=4, error="INCOMPLETE")
        self.assertEqual(err_prot["error"]["details"]["reason"], "PROTECTED_PATH")
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/dev"), base_sha)

    def test_gate_land_rejects_deleted_remote_branch_even_with_stale_local_tracking_ref(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-del")
        remote = self.root / "backend.git"
        (tree / "safe.py").write_text("v = 1\n", encoding="utf-8")
        self.git(tree, "add", "safe.py")
        self.git(tree, "commit", "-qm", "safe commit")
        tid = self.task("--branch", "feat-del", title="远端删分支禁止重建")["id"]
        self.call("gate", "run", "backend", tree, "--task", tid, *self.review_flags(tid, tree))

        # 远端删除 dev 分支，但本地 origin/dev 跟踪引用仍残留
        self.git(remote, "update-ref", "-d", "refs/heads/dev")
        self.assertTrue(self.git(tree, "rev-parse", "--verify", "refs/remotes/origin/dev"))

        err = self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err["error"]["details"]["reason"], "TARGET_BRANCH_MISSING")
        # 确认远端不会重建 refs/heads/dev
        proc = subprocess.run(
            ["git", "-C", str(remote), "rev-parse", "--verify", "refs/heads/dev"],
            capture_output=True, text=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null"),
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_retro_run_log_auto_mode_stats_isolation_and_symlink_fail_closed(self):
        shutil.copy2(ROOT / "scripts/retro.py", self.scripts)
        # 1. 默认 supervised Work：省略 --mode 自动取 supervised，不污染 events.jsonl
        tid = self.task("--branch", "feat-log", title="运行记账测试")["id"]
        entry_sup = self.call("retro", "run-log", "--outcome", "stopped", "--reason", "ambiguous_goal", "--task", tid)
        self.assertEqual(entry_sup["schema"], 1)
        self.assertEqual(entry_sup["work"], "demo")
        self.assertEqual(entry_sup["mode"], "supervised")
        self.assertEqual(entry_sup["task"], tid)
        self.assertEqual(entry_sup["outcome"], "stopped")
        self.assertEqual(entry_sup["reason"], "ambiguous_goal")

        # 2. 切换 closed-loop 后省略 --mode 自动取 closed-loop；支持显式 --mode 与不传 --task
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev"},
        })
        entry_loop = self.call("retro", "run-log", "--outcome", "merged", "--reason", "none", "--task", tid)
        self.assertEqual(entry_loop["mode"], "closed-loop")
        entry_explicit = self.call("retro", "run-log", "--outcome", "rejected", "--reason", "human_rejected", "--mode", "supervised")
        self.assertEqual(entry_explicit["mode"], "supervised")
        self.assertIsNone(entry_explicit["task"])

        # 3. 确认未向 events.jsonl 写入任何 retro 事件，且 retro stats 精准聚合 autonomy_runs
        events_path = self.root / ".local/retro/events.jsonl"
        if events_path.exists():
            ev_lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertFalse(any(e.get("cmd", "").startswith("retro") for e in ev_lines))
        st = self.call("retro", "stats", "--days", "14")
        self.assertEqual(st["total_events"], 0)
        self.assertEqual(st["failures"], 0)
        self.assertEqual(st["autonomy_runs"], {
            "total": 3,
            "by_outcome": {"merged": 1, "rejected": 1, "stopped": 1},
            "by_mode": {"closed-loop": 1, "supervised": 2},
            "top_reasons": [
                {"reason": "ambiguous_goal", "count": 1},
                {"reason": "human_rejected", "count": 1},
            ],
        })

        # 4. 非法参数与 runs.jsonl 为软链接时 fail-closed 拒绝
        self.invoke("retro", "run-log", "--outcome", "bad", "--reason", "none", code=2, error="INVALID_INPUT")
        self.invoke("retro", "run-log", "--outcome", "stopped", "--reason", "free-text", code=2, error="INVALID_INPUT")
        self.invoke("retro", "run-log", "--outcome", "stopped", "--reason", "gate_fail", "--mode", "auto", code=2, error="INVALID_INPUT")
        self.invoke("retro", "run-log", "--outcome", "stopped", "--reason", "gate_fail", "--task", "TASK-invalid", code=2, error="INVALID_INPUT")

        runs_path = self.root / ".local/retro/runs.jsonl"
        victim = self.root / "symlink-target.txt"
        victim.write_text("untouched\n", encoding="utf-8")
        runs_path.unlink()
        runs_path.symlink_to(victim)
        err_sym = self.invoke("retro", "run-log", "--outcome", "merged", "--reason", "none", code=4, error="INCOMPLETE")
        self.assertEqual(err_sym["error"]["details"]["reason"], "UNSAFE_PATH")
        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")

    def test_closed_loop_skill_discovered_in_coding_context_and_hidden_in_review_view(self):
        ctx = self.call("context")
        skill_map = {s["name"]: s for s in ctx["skills"]}
        self.assertIn("wf-closed-loop", skill_map)
        self.assertEqual(skill_map["wf-closed-loop"]["scope"], "pack")
        self.assertEqual(skill_map["wf-closed-loop"]["path"], "packs/coding/skills/wf-closed-loop/SKILL.md")
        self.assertFalse(skill_map["wf-closed-loop"]["description"].endswith("..."))

        skill_lines = (ROOT / "packs/coding/skills/wf-closed-loop/SKILL.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(skill_lines), 45)

        tid = self.task("--branch", "feat-skill", title="技能隔离校验")["id"]
        rctx = self.call("context", "--task", tid, "--view", "review")
        review_skill_names = [s["name"] for s in rctx.get("skills", ())]
        self.assertEqual(review_skill_names, ["wf-code-review"])
        self.assertNotIn("wf-closed-loop", review_skill_names)

    def test_closed_loop_consecutive_runs_and_review_rounds_consistency(self):
        # 1) 配置 closed-loop，确认 context 与 task check 均要求至少 1 轮盲审（与 gate land 一致）
        tree1 = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-run-1")
        shutil.copy2(ROOT / "scripts/worktree.sh", self.scripts / "worktree.sh")
        (tree1 / "run1.py").write_text("v = 1\n", encoding="utf-8")
        self.git(tree1, "add", "run1.py")
        self.git(tree1, "commit", "-qm", "flywheel run 1")
        sha1 = self.git(tree1, "rev-parse", "HEAD")

        tid1 = self.task("--branch", "feat-run-1", title="飞轮第 1 轮")["id"]
        self.call("gate", "run", "backend", tree1, "--task", tid1)
        chk1 = self.call("task", "check", tid1, code=4)
        self.assertEqual(chk1["code_review"]["required"], 1)
        self.assertIn("missing_code_review", chk1["gaps"])
        ctx1 = self.call("context", "--task", tid1)
        self.assertEqual(ctx1["review_target"]["required"], 1)
        self.assertEqual(ctx1["review_target"]["remaining"], 1)

        # 完成第 1 轮盲审并原子快进合入 origin/dev（此时 origin/dev 领先 origin/main 1 个提交）
        rev1 = self.call("task", "show", tid1)["rev"]
        self.call("task", "advance", tid1, "--rev", rev1, *self.review_flags(tid1, tree1))
        land1 = self.call("gate", "land", "backend", tree1, "--task", tid1)
        self.assertEqual(land1["sha"], sha1)
        self.call("task", "complete", tid1, "--rev", self.call("task", "show", tid1)["rev"])
        remote = self.root / "backend.git"
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/dev"), sha1)

        # 2) 第 2 轮飞轮：通过 wf worktree add 自动拉取并基于最新 origin/dev（sha1）建分支，能连续快进合入
        tid2 = self.task(title="飞轮第 2 轮")["id"]
        self.call("worktree", "add", "backend", "feat-run-2", "--task", tid2)
        tree2 = self.root / "trees/demo-backend-core/feat-run-2"
        self.assertEqual(self.git(tree2, "rev-parse", "HEAD"), sha1)
        (tree2 / "run2.py").write_text("v = 2\n", encoding="utf-8")
        self.git(tree2, "add", "run2.py")
        self.git(tree2, "commit", "-qm", "flywheel run 2")
        sha2 = self.git(tree2, "rev-parse", "HEAD")

        self.call("gate", "run", "backend", tree2, *self.review_flags(tid2, tree2))
        t2_doc = self.call("task", "show", tid2)
        self.assertEqual(t2_doc["baselines"]["backend"], sha1)
        land2 = self.call("gate", "land", "backend", tree2, "--task", tid2)
        self.assertEqual(land2["sha"], sha2)
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/dev"), sha2)
        self.assertEqual(self.git(tree2, "rev-parse", "HEAD~1"), sha1)
        self.call("task", "complete", tid2, "--rev", self.call("task", "show", tid2)["rev"])

    def test_p0_baseline_isolation_target_switch_rollback_and_worktree_fail_closed(self):
        tree1 = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-r1-sql")
        shutil.copy2(ROOT / "scripts/worktree.sh", self.scripts / "worktree.sh")
        remote = self.root / "backend.git"

        # 1) R1 改 SQL（命中 database -> standard）并落盘到 dev
        (tree1 / "db/migrations").mkdir(parents=True)
        (tree1 / "db/migrations/001.sql").write_text("SELECT 1;\n", encoding="utf-8")
        self.git(tree1, "add", "db/migrations/001.sql")
        self.git(tree1, "commit", "-qm", "r1 sql")
        sha1 = self.git(tree1, "rev-parse", "HEAD")
        tid1 = self.task("--branch", "feat-r1-sql", "--acceptance", "R1 SQL 自治合入", title="R1 SQL")["id"]
        self.call("gate", "run", "backend", tree1, "--task", tid1, *self.review_flags(tid1, tree1))
        self.assertEqual(self.call("task", "show", tid1)["level"], "standard")
        self.call("gate", "land", "backend", tree1, "--task", tid1)
        self.call("task", "complete", tid1, "--rev", self.call("task", "show", tid1)["rev"])

        # 2) main 独立前移（dev 落后 main），R2 只改普通文案：不得继承 R1 的 SQL 风险（保持 light），基线为 sha1
        self.git(tree1, "switch", "-q", "main")
        (tree1 / "main_only.txt").write_text("main moved\n", encoding="utf-8")
        self.git(tree1, "add", "main_only.txt")
        self.git(tree1, "commit", "-qm", "main advance")
        self.git(tree1, "push", "-q", "origin", "main")
        self.git(tree1, "fetch", "-q", "origin", "main")

        tid2 = self.task(title="R2 仅改文案")["id"]
        self.call("worktree", "add", "backend", "feat-r2-copy", "--task", tid2)
        tree2 = self.root / "trees/demo-backend-core/feat-r2-copy"
        self.assertEqual(self.git(tree2, "rev-parse", "HEAD"), sha1)
        (tree2 / "copy.txt").write_text("hello\n", encoding="utf-8")
        self.git(tree2, "add", "copy.txt")
        self.git(tree2, "commit", "-qm", "r2 copy only")
        sha2 = self.git(tree2, "rev-parse", "HEAD")

        self.call("gate", "run", "backend", tree2, "--task", tid2, *self.review_flags(tid2, tree2))
        t2_doc = self.call("task", "show", tid2)
        self.assertEqual(t2_doc["level"], "light")
        self.assertEqual(t2_doc["risk_factors"], [])
        self.assertEqual(t2_doc["baselines"]["backend"], sha1)

        # 3) 切换 target_branch 到指向同一 SHA（sha1）的新分支 dev-b：旧门禁与旧盲审必须立即失效，不能跨分支误复用
        self.git(remote, "branch", "dev-b", sha1)
        self.git(tree2, "fetch", "-q", "origin", "+refs/heads/dev-b:refs/remotes/origin/dev-b")
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev-b", "protected_paths": ["protected/*"]},
        })
        err_sw = self.invoke("gate", "land", "backend", tree2, "--task", tid2, code=4, error="INCOMPLETE")
        self.assertIn("变更", err_sw["error"]["message"])
        chk_sw = self.call("task", "check", tid2, code=4)
        self.assertIn("backend:stale_gate", chk_sw["gaps"])

        # 切回 dev 后恢复有效；此时模拟远端无受保护文件的静默回滚（R != B），gate land 必须拒绝（non-fast-forward）
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {"mode": "closed-loop", "target_branch": "dev", "protected_paths": ["protected/*"]},
        })
        init_sha = self.git(tree2, "rev-parse", "HEAD~2")
        self.git(remote, "update-ref", "refs/heads/dev", init_sha)
        err_rb = self.invoke("gate", "land", "backend", tree2, "--task", tid2, code=4, error="INCOMPLETE")
        self.assertEqual(err_rb["error"]["details"]["reason"], "NON_FAST_FORWARD")

        # 恢复远端 dev=sha1 后正常 land，随后即使先删除工作树，task check 与 task complete 依然无需重测直接通过
        self.git(remote, "update-ref", "refs/heads/dev", sha1)
        land2 = self.call("gate", "land", "backend", tree2, "--task", tid2)
        self.assertEqual(land2["sha"], sha2)
        self.call("worktree", "remove", "backend", tree2)
        self.assertTrue(self.call("task", "check", tid2)["ready"])
        self.assertEqual(self.call("task", "complete", tid2, "--rev", self.call("task", "show", tid2)["rev"])["status"], "done")

        # 4) workflow.json 损坏时 worktree.sh 与 wf worktree add 均必须 fail-closed 中止，绝不静默回落默认分支
        tid3 = self.task(title="损坏配置测试")["id"]
        (self.home / "config/workflow.json").write_text("{broken json", encoding="utf-8")
        self.invoke("worktree", "add", "backend", "feat-bad-cfg", "--task", tid3, code=2, error="INVALID_DATA")
        direct_wt = subprocess.run(
            ["bash", str(self.scripts / "worktree.sh"), "add", "backend", "feat-bad-cfg"],
            cwd=str(self.root),
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "WF_WORK": "demo"},
            capture_output=True, text=True,
        )
        self.assertNotEqual(direct_wt.returncode, 0)
        self.assertIn("工作流自治配置无效", direct_wt.stderr + direct_wt.stdout)
        self.assertFalse((self.root / "trees/demo-backend-core/feat-bad-cfg").exists())

    def test_closed_loop_rework_limit_hard_fuse_and_manual_unlock(self):
        tree = self._setup_closed_loop(target_branch="dev", protected_paths=("protected/*",), branch="feat-fuse")
        (tree / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.git(tree, "add", "app.py")
        self.git(tree, "commit", "-qm", "v1")
        tid = self.task("--branch", "feat-fuse", title="闭环返工硬熔断")["id"]

        # 1) light 任务 max_rework_rounds=1：第 1 次 blocked 自动写入 blocker 触发硬熔断
        self.call("gate", "run", "backend", tree, "--task", tid)
        ctx1 = self.call("context", "--task", tid, "--tree", tree)
        b1 = ctx1["review_target"]["binding_id"]
        adv_blk = self.invoke(
            "task", "advance", tid, "--rev", str(self.call("task", "show", tid)["rev"]),
            "--tree", tree, "--review", "blocked", "--reviewer", "rev-1", "--review-of", b1,
        )
        self.assertTrue(any("已达上限" in w for w in adv_blk["warnings"]))
        doc_fused = self.call("task", "show", tid)
        self.assertIn("已达上限", doc_fused.get("blocker") or "")

        # 2) 熔断期间：继续改代码跑 gate run 或尝试 gate land / task check 均被硬拒绝
        (tree / "app.py").write_text("x = 2\n", encoding="utf-8")
        self.git(tree, "add", "app.py")
        self.git(tree, "commit", "-qm", "v2 while fused")
        err_run = self.invoke("gate", "run", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err_run["error"]["details"]["reason"], "REWORK_LIMIT_FUSED")
        err_land = self.invoke("gate", "land", "backend", tree, "--task", tid, code=4, error="INCOMPLETE")
        self.assertEqual(err_land["error"]["details"]["reason"], "REWORK_LIMIT_FUSED")
        chk = self.call("task", "check", tid, code=4)
        self.assertIn("blocked", chk["gaps"])

        # 3) 人工拍板解除阻塞（--blocker ""）后恢复正常门禁、盲审、自动落地与结案
        self.call("task", "advance", tid, "--rev", str(doc_fused["rev"]), "--blocker", "")
        self.call("gate", "run", "backend", tree, "--task", tid, *self.review_flags(tid, tree, reviewer="rev-2"))
        land = self.call("gate", "land", "backend", tree, "--task", tid)
        self.assertEqual(land["sha"], self.git(tree, "rev-parse", "HEAD"))
        self.assertEqual(self.call("task", "complete", tid, "--rev", self.call("task", "show", tid)["rev"])["status"], "done")

        # 4) gate run --review blocked 路径在 closed-loop 下同样触发自动硬熔断
        tid2 = self.task(title="gate run blocked 硬熔断")["id"]
        shutil.copy2(ROOT / "scripts/worktree.sh", self.scripts / "worktree.sh")
        self.call("worktree", "add", "backend", "feat-fuse-2", "--task", tid2)
        tree2 = self.root / "trees/demo-backend-core/feat-fuse-2"
        (tree2 / "app.py").write_text("x = 3\n", encoding="utf-8")
        self.git(tree2, "add", "app.py")
        self.git(tree2, "commit", "-qm", "v3")
        ctx2 = self.call("context", "--task", tid2, "--tree", tree2)
        b2 = ctx2["review_target"]["binding_id"]
        self.call("gate", "run", "backend", tree2, "--task", tid2,
                  "--review", "blocked", "--reviewer", "rev-3", "--review-of", b2)
        self.assertIn("已达上限", self.call("task", "show", tid2).get("blocker") or "")
        err_run2 = self.invoke("gate", "run", "backend", tree2, "--task", tid2, code=4, error="INCOMPLETE")
        self.assertEqual(err_run2["error"]["details"]["reason"], "REWORK_LIMIT_FUSED")


if __name__ == "__main__":
    unittest.main()
