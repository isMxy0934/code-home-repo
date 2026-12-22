"""验证 V6 Phase 1 微内核注册表：StageSpec、WorkflowSpec、guards/prepare、不可降级门禁与动态 CLI 校验。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow import core, registry  # noqa: E402


class RegistryTests(unittest.TestCase):
    def test_builtin_coding_workflow_fact_states_and_aliases(self):
        wf = registry.default_workflow()
        self.assertEqual(wf.pack, "coding")
        self.assertEqual(wf.default_task_type, "delivery")
        self.assertEqual(set(wf.task_types), {"delivery", "replay", "review", "investigation"})
        delivery = wf.task_type("delivery")
        self.assertTrue(delivery.has_guard("git_gate"))
        self.assertTrue(delivery.has_guard("code_review"))
        self.assertTrue(delivery.has_prepare("classify_coding_risk"))
        self.assertEqual(delivery.initial_stage, "active")
        self.assertEqual(set(delivery.stages), {"active", "observing"})
        self.assertEqual(delivery.resolve_stage_name("verifying"), "active")
        self.assertEqual(delivery.resolve_stage_name("implementing"), "active")
        self.assertEqual(delivery.validate_transition("active", "observing").name, "observing")
        self.assertEqual(delivery.validate_transition("observing", "active").name, "active")
        self.assertEqual(delivery.validate_transition("accepted", "verifying").name, "active")

    def test_coding_delivery_immutable_guards_cannot_be_stripped(self):
        wf = registry.default_workflow()
        orig = wf.task_type("delivery")
        weakened = registry.TaskTypeSpec(
            name="delivery",
            initial_stage=orig.initial_stage,
            stages=orig.stages,
            create_guards=("requires_resource",),
            complete_guards=("no_blocker",),
        )
        bad_wf = registry.WorkflowSpec(
            pack="coding",
            default_task_type="delivery",
            entities=wf.entities,
            task_types={"delivery": weakened},
        )
        with self.assertRaises(core.Error) as err:
            registry.validate_workflow_spec(bad_wf)
        self.assertEqual(err.exception.code, "INVALID_DATA")
        self.assertIn("git_gate", str(err.exception))
        self.assertIn("code_review", str(err.exception))

    def test_invalid_transition_and_unknown_guard_rejected(self):
        bad_stage = registry.StageSpec("start", "开始", ("missing_stage",))
        bad_type = registry.TaskTypeSpec("demo", initial_stage="start", stages={"start": bad_stage})
        with self.assertRaises(core.Error) as err:
            registry.validate_workflow_spec(registry.WorkflowSpec("demo_pack", "demo", ("task",), {"demo": bad_type}))
        self.assertEqual(err.exception.code, "INVALID_DATA")

        bad_guard_stage = registry.StageSpec("start", "开始", (), enter_guards=("no_such_guard",))
        bad_guard_type = registry.TaskTypeSpec("demo", initial_stage="start", stages={"start": bad_guard_stage})
        with self.assertRaises(core.Error) as err2:
            registry.validate_workflow_spec(
                registry.WorkflowSpec("demo_pack", "demo", ("task",), {"demo": bad_guard_type})
            )
        self.assertEqual(err2.exception.code, "INVALID_DATA")

        for bad_aliases in ({"start": "start"}, {"done": "start"}):
            bad_alias_type = registry.TaskTypeSpec(
                "demo", initial_stage="start",
                stages={"start": registry.StageSpec("start", "开始", ())},
                stage_aliases=bad_aliases,
            )
            with self.assertRaises(core.Error) as err3:
                registry.validate_workflow_spec(
                    registry.WorkflowSpec("demo_pack", "demo", ("task",), {"demo": bad_alias_type})
                )
            self.assertEqual(err3.exception.code, "INVALID_DATA")

    def test_custom_workflow_stages_guards_and_prepare(self):
        guard_calls = []
        prep_calls = []

        def custom_guard(ctx):
            guard_calls.append(ctx["stage"].name)
            core.require(ctx["doc"].get("outline_ready"), "缺少已确认脚本。", "INCOMPLETE")

        def custom_prepare(ctx):
            prep_calls.append(ctx["stage"].name)
            ctx["doc"]["prepared_stage"] = ctx["stage"].name

        registry.register_guard("test_outline_ready", custom_guard)
        registry.register_prepare("test_mark_prepared", custom_prepare)
        self.addCleanup(lambda: registry._GUARDS.pop("test_outline_ready", None))
        self.addCleanup(lambda: registry._PREPARES.pop("test_mark_prepared", None))

        media_stages = {
            "briefing": registry.StageSpec("briefing", "选题", ("drafting",), human_gate=True),
            "drafting": registry.StageSpec("drafting", "脚本", ("producing",), human_gate=True),
            "producing": registry.StageSpec(
                "producing", "制作", ("reviewing",),
                enter_guards=("test_outline_ready",), enter_prepare=("test_mark_prepared",),
            ),
            "reviewing": registry.StageSpec("reviewing", "审片", ("drafting", "producing"), human_gate=True),
        }
        media_wf = registry.WorkflowSpec(
            pack="test_media",
            default_task_type="content",
            entities=("rules", "idea", "plan", "task", "verify"),
            task_types={
                "content": registry.TaskTypeSpec(
                    name="content",
                    initial_stage="briefing",
                    stages=media_stages,
                    requires_resource=False,
                    complete_guards=("no_blocker",),
                )
            },
        )
        registry.register_workflow(media_wf)
        self.addCleanup(lambda: registry._WORKFLOWS.pop("test_media", None))

        spec = registry.get_workflow("test_media").task_type("content")
        next_stage = spec.validate_transition("drafting", "producing")
        doc = {"status": "drafting", "outline_ready": False}
        with self.assertRaises(core.Error) as err:
            registry.run_guards(next_stage.enter_guards, {"doc": doc, "stage": next_stage})
        self.assertEqual(err.exception.code, "INCOMPLETE")

        doc["outline_ready"] = True
        registry.run_guards(next_stage.enter_guards, {"doc": doc, "stage": next_stage})
        registry.run_prepares(next_stage.enter_prepare, {"doc": doc, "stage": next_stage})
        self.assertEqual(doc["prepared_stage"], "producing")
        self.assertEqual(guard_calls, ["producing", "producing"])
        self.assertEqual(prep_calls, ["producing"])

    def test_dynamic_cli_validates_type_stage_and_default_idempotency(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "home"
        root.mkdir()
        for item in ("wf", "scripts", "packs"):
            src = ROOT / item
            if src.is_dir():
                import shutil
                shutil.copytree(src, root / item, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                import shutil
                shutil.copy2(src, root / item)
        repo_dir = Path(tmp.name).resolve() / "app"
        repo_dir.mkdir()
        wdir = root / "work/acme/config"
        wdir.mkdir(parents=True)
        (wdir / "work.json").write_text(json.dumps({
            "schema": 1, "name": "acme", "rev": 1, "status": "active", "repos": ["app"], "env": {}
        }), encoding="utf-8")
        (wdir / "repos.json").write_text(json.dumps({
            "baseDir": str(repo_dir.parent),
            "worktreeBaseDir": str(Path(tmp.name).resolve() / "wt"),
            "repos": [{
                "alias": "app", "name": "app", "mode": "active", "path": str(repo_dir),
                "remote": "https://example.invalid/app.git", "defaultBranch": "main",
                "stack": "Python", "contextFiles": [],
            }],
        }), encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"

        def run_wf(*args, code=0):
            p = subprocess.run([str(root / "wf"), "--work", "acme", *args],
                               cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, code, (args, p.stdout, p.stderr))
            return json.loads(p.stdout)

        # 非法类型格式与未注册类型均返回 INVALID_INPUT
        bad_fmt = run_wf("task", "create", "--repo", "app", "--type", "BAD!", "--title", "x", code=2)
        self.assertEqual(bad_fmt["error"]["code"], "INVALID_INPUT")
        bad_type = run_wf("task", "create", "--repo", "app", "--type", "nonexistent", "--title", "x", code=2)
        self.assertEqual(bad_type["error"]["code"], "INVALID_INPUT")

        # 省略 --type 时解析为默认 delivery，且与显式 --type delivery 共享幂等键
        created = run_wf("task", "create", "--repo", "app", "--title", "默认类型任务", "--key", "idem-1")
        tid = created["result"]["id"]
        self.assertEqual(created["result"]["type"], "delivery")
        replayed = run_wf("task", "create", "--repo", "app", "--type", "delivery",
                          "--title", "默认类型任务", "--key", "idem-1")
        self.assertTrue(replayed["result"]["replayed"])
        self.assertEqual(replayed["result"]["id"], tid)

        # 未注册阶段返回 INVALID_INPUT
        bad_stage = run_wf("task", "advance", tid, "--stage", "not_a_stage", "--rev", "1", code=2)
        self.assertEqual(bad_stage["error"]["code"], "INVALID_INPUT")


if __name__ == "__main__":
    unittest.main()
