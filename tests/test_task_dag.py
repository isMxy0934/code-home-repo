"""Task DAG 依赖校验、全链路防抢跑门禁、队列/急刹信号与 3-Task 离线沙盒闭环回归测试。"""
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from test_workflow_cli import CLI
from workflow import core, dag


class TaskDagTests(CLI):
    def _write_work_workflow(self, payload):
        wf_path = self.home / "config/workflow.json"
        wf_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _setup_closed_loop(self, *, target_branch="auto-dev", branch="feat-seed"):
        self._write_work_workflow({
            "schema": 1,
            "autonomy": {
                "mode": "closed-loop",
                "target_branch": target_branch,
                "protected_paths": ["protected/*"],
            },
        })
        tree = self.gate_fixture(alias="backend", branch=branch)
        shutil.copy2(ROOT / "scripts/worktree.sh", self.scripts / "worktree.sh")
        self.git(tree, "push", "-q", "origin", f"main:refs/heads/{target_branch}")
        self.git(tree, "fetch", "-q", "origin", target_branch)
        return tree

    def _confirmed_plan(self, title="DAG 实施方案"):
        p = self.call("plan", "create", "--repo", "backend", "--title", title, data={"body": "## 阶段\n- 切片 1"})
        self.call("plan", "confirm", p["id"], "--rev", str(p["rev"]))
        return p["id"]

    def test_zero_migration_index_rebuild_and_frontmatter_cleanliness(self):
        # 1) 无依赖单任务不落盘 depends_on，兼容既有全部读取逻辑
        t1 = self.task(title="历史无依赖任务")
        t1_path = self.home / "tasks" / f"{t1['id']}.md"
        self.assertNotIn("depends_on", t1_path.read_text(encoding="utf-8"))

        t2 = self.task("--depends-on", t1["id"], title="带依赖任务")
        t2_path = self.home / "tasks" / f"{t2['id']}.md"
        self.assertIn("depends_on", t2_path.read_text(encoding="utf-8"))
        self.assertEqual(t2["depends_on"], [t1["id"]])

        # 2) 验证 deps 独立表与 edges 隔离，以及模拟旧 INDEX_VERSION=2 索引自动全量重建到 v3
        self.call("task", "show", t2["id"])
        db_path = self.root / "tmp/cache/sqlite/demo/index.db"
        self.assertTrue(db_path.is_file())
        with sqlite3.connect(db_path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT src, dst FROM deps").fetchall(), [(t2["id"], t1["id"])])
            self.assertNotIn((t2["id"], t1["id"]), db.execute("SELECT src, dst FROM edges").fetchall())
            # 模拟 v2 旧索引（无 deps 表）
            db.execute("DROP TABLE deps")
            db.execute("PRAGMA user_version = 2")

        shown = self.call("task", "show", t2["id"])
        self.assertEqual(shown["depends_on"], [t1["id"]])
        self.assertEqual(shown["blocked_by"][0]["id"], t1["id"])
        with sqlite3.connect(db_path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT src, dst FROM deps").fetchall(), [(t2["id"], t1["id"])])

        # 3) 清空 depends_on 时从 Markdown frontmatter 彻底移除键
        unlinked = self.call("task", "link", t2["id"], "--rev", str(t2["rev"]), "--remove-depends-on", t1["id"])
        self.assertNotIn("depends_on", unlinked)
        self.assertNotIn("depends_on", t2_path.read_text(encoding="utf-8"))

    def test_validation_cycles_cross_work_and_cancelled_creation_rejected(self):
        t1 = self.task(title="节点 T1")["id"]
        t2 = self.task("--depends-on", t1, title="节点 T2")["id"]
        t3 = self.task("--depends-on", t2, title="节点 T3")["id"]

        # 非法 ID 格式拒绝
        self.invoke("task", "create", "--repo", "backend", "--title", "坏 ID",
                    "--depends-on", "BAD-123", code=2, error="INVALID_INPUT")
        self.invoke("task", "create", "--repo", "backend", "--title", "非 Task ID",
                    "--depends-on", "PLAN-0123456789ab", code=2, error="INVALID_INPUT")

        # 自依赖拒绝（返回精确环路径）
        err_self = self.invoke("task", "link", t1, "--rev", "1", "--depends-on", t1, code=3, error="CONFLICT")
        self.assertEqual(err_self["error"]["cycle"], [t1, t1])

        # 2 节点环拒绝：T2 -> T1，尝试加 T1 -> T2
        err_2 = self.invoke("task", "link", t1, "--rev", "1", "--depends-on", t2, code=3, error="CONFLICT")
        self.assertEqual(err_2["error"]["cycle"], [t1, t2, t1])

        # 3 节点环拒绝：T3 -> T2 -> T1，尝试加 T1 -> T3
        err_3 = self.invoke("task", "link", t1, "--rev", "1", "--depends-on", t3, code=3, error="CONFLICT")
        self.assertEqual(err_3["error"]["cycle"], [t1, t3, t2, t1])

        # 禁止新建依赖已 cancelled 任务
        tc = self.task(title="将取消任务")
        self.call("task", "cancel", tc["id"], "--rev", str(tc["rev"]), "--reason", "放弃方案")
        self.invoke("task", "create", "--repo", "backend", "--title", "依赖已取消",
                    "--depends-on", tc["id"], code=2, error="INVALID_STATE")
        self.invoke("task", "link", t1, "--rev", "1", "--depends-on", tc["id"], code=2, error="INVALID_STATE")

        # 跨 Work 物理隔离拒绝
        other_cfg = self.root / "work/other/config/repos.json"
        other_cfg.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.home / "config/repos.json", other_cfg)
        self.call("work", "create", "other", "--repo", "backend")
        other_t = self.call("--work", "other", "task", "create", "--repo", "backend", "--title", "跨区任务")["id"]
        self.invoke("--work", "demo", "task", "create", "--repo", "backend", "--title", "跨区依赖",
                    "--depends-on", other_t, code=2, error="NOT_FOUND")

    def test_upstream_cancel_warns_blocks_and_doctor_static_checks(self):
        t1 = self.task(title="上游 T1")
        t2 = self.task("--depends-on", t1["id"], title="下游 T2")

        # 裁决 3：cancel 上游允许止损，强告警并返回 impacted_dependents
        cancelled = self.invoke("task", "cancel", t1["id"], "--rev", str(t1["rev"]), "--reason", "需求变更止损")
        self.assertTrue(any("受影响" in w and t2["id"] in w for w in cancelled["warnings"]))
        self.assertEqual([x["id"] for x in cancelled["result"]["impacted_dependents"]], [t2["id"]])

        # 下游绝不放行：进入 stalled (upstream_cancelled) 并触发 escalation_needed=true
        chk = self.call("task", "check", t2["id"], code=4)
        self.assertFalse(chk["ready"])
        self.assertIn(f"dep:{t1['id']}:upstream_cancelled", chk["gaps"])
        self.assertEqual(chk["blocked_by"][0]["reason"], "upstream_cancelled")

        dash = self.call("dashboard")
        self.assertTrue(dash["dag"]["escalation_needed"])
        stalled_map = {x["id"]: x for x in dash["dag"]["stalled_tasks"]}
        self.assertIn(t2["id"], stalled_map)
        self.assertIn("upstream_cancelled", stalled_map[t2["id"]]["stall_reasons"])
        self.assertEqual(self.call("task", "list", "--ready")["items"], [])

        # 解绑已取消上游后立即恢复就绪
        self.call("task", "link", t2["id"], "--rev", str(t2["rev"]), "--remove-depends-on", t1["id"])
        ready_ids = [x["id"] for x in self.call("task", "list", "--ready")["items"]]
        self.assertEqual(ready_ids, [t2["id"]])
        self.assertFalse(self.call("dashboard")["dag"]["escalation_needed"])

        # doctor 静检：断链与环路
        t2_file = self.home / "tasks" / f"{t2['id']}.md"
        raw = t2_file.read_text(encoding="utf-8")
        head, sep, body = raw.partition("\n---\n")
        meta = json.loads(head[4:])
        meta["depends_on"] = ["TASK-000000000000"]
        t2_file.write_text("---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True) + sep + body, encoding="utf-8")

        # missing_dependency 也能被 dashboard.dag 捕获并触发 escalation_needed
        dash_miss = self.call("dashboard")
        self.assertTrue(dash_miss["dag"]["escalation_needed"])
        self.assertIn("missing_dependency", dash_miss["dag"]["stalled_tasks"][0]["stall_reasons"])
        err_doc_miss = self.invoke("doctor", code=2, error="INVALID_DATA")
        self.assertEqual(err_doc_miss["error"]["missing_dependencies"], [[t2["id"], "TASK-000000000000"]])

        # 注入静态 2 节点环，doctor 必须检出
        t3 = self.task(title="环节点 T3")
        t3_file = self.home / "tasks" / f"{t3['id']}.md"
        meta["depends_on"] = [t3["id"]]
        t2_file.write_text("---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True) + sep + body, encoding="utf-8")
        raw3 = t3_file.read_text(encoding="utf-8")
        h3, s3, b3 = raw3.partition("\n---\n")
        m3 = json.loads(h3[4:])
        m3["depends_on"] = [t2["id"]]
        t3_file.write_text("---\n" + json.dumps(m3, ensure_ascii=False, sort_keys=True) + s3 + b3, encoding="utf-8")
        err_doc_cyc = self.invoke("doctor", code=2, error="INVALID_DATA")
        self.assertGreaterEqual(len(err_doc_cyc["error"]["cycle"]), 3)

    def test_hard_guards_anti_jumping_closed_loop_unlink_and_review_isolation(self):
        tree_seed = self._setup_closed_loop(target_branch="auto-dev", branch="feat-seed")
        plan_id = self._confirmed_plan("防抢跑与盲审隔离方案")

        t1 = self.task("--link", plan_id, "--branch", "feat-seed", title="上游 T1")
        t2 = self.task("--link", plan_id, "--depends-on", t1["id"], title="下游 T2")

        # 裁决 1：上游未 done 时，worktree add / gate run / gate push / gate land / advance --stage / complete 全部硬阻断
        for op_args in (
            ("worktree", "add", "backend", "feat-t2-early", "--task", t2["id"]),
            ("gate", "run", "backend", tree_seed, "--task", t2["id"], "--dry-run"),
            ("gate", "push", "backend", tree_seed, "--task", t2["id"], "--dry-run"),
            ("gate", "land", "backend", tree_seed, "--task", t2["id"], "--dry-run"),
            ("task", "advance", t2["id"], "--rev", str(t2["rev"]), "--stage", "observing"),
        ):
            err = self.invoke(*op_args, code=4, error="INCOMPLETE")
            self.assertEqual(err["error"]["reason"], "UPSTREAM_UNFINISHED", op_args)
            self.assertEqual(err["error"]["blocked_by"][0]["id"], t1["id"])

        # 无 --stage 的元信息更新不被阻断
        adv_meta = self.call("task", "advance", t2["id"], "--rev", str(t2["rev"]), "--decision", "先补充方案决策")
        self.assertEqual(adv_meta["decisions"], ["先补充方案决策"])

        # task complete 硬阻断
        err_comp = self.invoke("task", "complete", t2["id"], "--rev", str(adv_meta["rev"]), code=4, error="INCOMPLETE")
        self.assertIn(f"dep:{t1['id']}:pending", err_comp["error"]["gaps"])

        # 裁决 2：closed-loop 自治模式禁止自动解除非 cancelled 上游依赖
        err_unlink = self.invoke("task", "link", t2["id"], "--rev", str(adv_meta["rev"]),
                                 "--remove-depends-on", t1["id"], code=2, error="FORBIDDEN")
        self.assertEqual(err_unlink["error"]["reason"], "CLOSED_LOOP_UNLINK_FORBIDDEN")

        # 视图验证：task show（单条 & 批量）、context siblings、plan show default vs review 物理隔离
        show_t1 = self.call("task", "show", t1["id"])
        self.assertEqual(show_t1["dependents"], [t2["id"]])
        show_t2 = self.call("task", "show", t2["id"])
        self.assertEqual(show_t2["depends_on"], [t1["id"]])
        self.assertEqual(show_t2["blocked_by"][0]["id"], t1["id"])
        batch = self.call("task", "show", t1["id"], t2["id"])["items"]
        self.assertEqual(batch[0]["dependents"], [t2["id"]])
        self.assertEqual(batch[1]["depends_on"], [t1["id"]])

        ctx_t1 = self.call("context", "--task", t1["id"])
        sib = next(s for s in ctx_t1["siblings"] if s["id"] == t2["id"])
        self.assertEqual(sib["depends_on"], [t1["id"]])

        plan_def = self.call("plan", "show", plan_id)
        self.assertIn("dag_summary", plan_def)
        self.assertEqual(plan_def["dag_summary"]["ready"], [t1["id"]])
        self.assertEqual(plan_def["dag_summary"]["blocked"], [t2["id"]])

        # 盲审视图物理隔离：plan show --view review 与 context --view review 零泄漏
        plan_rev = self.call("plan", "show", plan_id, "--view", "review")
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, plan_rev)
        ctx_rev = self.call("context", "--task", t2["id"], "--view", "review")
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on", "siblings"):
            self.assertNotIn(forbidden, ctx_rev)
            self.assertNotIn(forbidden, ctx_rev["task"])

        # 上游取消后，closed-loop 允许显式清理 upstream_cancelled 依赖
        self.call("task", "cancel", t1["id"], "--rev", str(t1["rev"]), "--reason", "上游作废")
        unlinked = self.call("task", "link", t2["id"], "--rev", str(adv_meta["rev"]), "--remove-depends-on", t1["id"])
        self.assertNotIn("depends_on", unlinked)

        # 验证 task_blocked 与 failed_gate 纯派生 stalled_tasks
        t_blk = self.task(title="手动阻塞任务")
        self.call("task", "advance", t_blk["id"], "--rev", str(t_blk["rev"]), "--blocker", "等待外部接口")
        dash_blk = self.call("dashboard")
        self.assertTrue(dash_blk["dag"]["escalation_needed"])
        blk_entry = next(x for x in dash_blk["dag"]["stalled_tasks"] if x["id"] == t_blk["id"])
        self.assertEqual(blk_entry["stall_reasons"], ["task_blocked"])

        # 模拟 failed_gate（在 gate_rechecks 中记录 failed）
        t_blk_file = self.home / "tasks" / f"{t_blk['id']}.md"
        raw = t_blk_file.read_text(encoding="utf-8")
        h, s, b = raw.partition("\n---\n")
        m = json.loads(h[4:])
        m["blocker"] = ""
        m["gate_rechecks"] = {"backend": {"started": "2026-01-01T00:00:00Z", "status": "failed"}}
        t_blk_file.write_text("---\n" + json.dumps(m, ensure_ascii=False, sort_keys=True) + s + b, encoding="utf-8")
        dash_fg = self.call("dashboard")
        fg_entry = next(x for x in dash_fg["dag"]["stalled_tasks"] if x["id"] == t_blk["id"])
        self.assertEqual(fg_entry["stall_reasons"], ["failed_gate"])

    def test_e2e_sandbox_3task_dag_closed_loop_and_rework_fuse_freeze(self):
        """端到端离线沙盒：Plan(confirmed) -> T1 ∥ T2 -> T3（并发、non_ff rebase、解锁合入）+ T4 -> T5 熔断急刹。"""
        self._setup_closed_loop(target_branch="auto-dev", branch="feat-seed")
        remote = self.root / "backend.git"
        plan_id = self._confirmed_plan("3-Task 并行收敛闭环方案")

        t1 = self.task("--link", plan_id, title="T1 核心模型")["id"]
        t2 = self.task("--link", plan_id, title="T2 索引模块")["id"]
        t3 = self.task("--link", plan_id, "--depends-on", f"{t1},{t2}", title="T3 集成收敛")["id"]

        # 1) 初始队列：ready=[T1, T2], blocked=[T3]
        dag0 = self.call("plan", "show", plan_id)["dag_summary"]
        self.assertEqual(set(dag0["ready"]), {t1, t2})
        self.assertEqual(dag0["blocked"], [t3])
        self.assertFalse(dag0["escalation_needed"])
        self.assertEqual({x["id"] for x in self.call("task", "list", "--ready")["items"]}, {t1, t2})

        # T3 抢跑 worktree add / task complete 均被硬拦
        err_t3_wt = self.invoke("worktree", "add", "backend", "feat-t3", "--task", t3, code=4, error="INCOMPLETE")
        self.assertEqual(err_t3_wt["error"]["reason"], "UPSTREAM_UNFINISHED")
        self.invoke("task", "complete", t3, "--rev", "1", code=4, error="INCOMPLETE")

        # 2) T1 与 T2 基于初始 origin/auto-dev 并发创建工作树并各自提交
        self.call("worktree", "add", "backend", "feat-t1", "--task", t1)
        self.call("worktree", "add", "backend", "feat-t2", "--task", t2)
        tree1 = self.root / "trees/demo-backend-core/feat-t1"
        tree2 = self.root / "trees/demo-backend-core/feat-t2"

        (tree1 / "mod_t1.py").write_text("T1 = True\n", encoding="utf-8")
        self.git(tree1, "add", "mod_t1.py")
        self.git(tree1, "commit", "-qm", "feat: t1")
        sha1 = self.git(tree1, "rev-parse", "HEAD")

        (tree2 / "mod_t2.py").write_text("T2 = True\n", encoding="utf-8")
        self.git(tree2, "add", "mod_t2.py")
        self.git(tree2, "commit", "-qm", "feat: t2")

        # T1 先跑门禁、独立盲审、gate land 并 complete
        self.call("gate", "run", "backend", tree1, "--task", t1, *self.review_flags(t1, tree1, reviewer="rev-t1"))
        land1 = self.call("gate", "land", "backend", tree1, "--task", t1)
        self.assertEqual(land1["sha"], sha1)
        self.call("task", "complete", t1, "--rev", str(self.call("task", "show", t1)["rev"]))

        # T1 完成后 T3 仍被 T2 阻塞
        chk_t3_mid = self.call("task", "check", t3, code=4)
        self.assertEqual([b["id"] for b in chk_t3_mid["blocked_by"]], [t2])
        self.invoke("worktree", "add", "backend", "feat-t3", "--task", t3, code=4, error="INCOMPLETE")

        # 3) T2 门禁+盲审通过后尝试 gate land 遇到 NON_FAST_FORWARD -> rebase 重测后成功 land + complete
        self.call("gate", "run", "backend", tree2, "--task", t2, *self.review_flags(t2, tree2, reviewer="rev-t2a"))
        err_nff = self.invoke("gate", "land", "backend", tree2, "--task", t2, code=4, error="INCOMPLETE")
        self.assertEqual(err_nff["error"]["details"]["reason"], "NON_FAST_FORWARD")

        self.git(tree2, "fetch", "-q", "origin", "auto-dev")
        self.git(tree2, "rebase", "-q", "origin/auto-dev")
        sha2 = self.git(tree2, "rev-parse", "HEAD")
        self.call("gate", "run", "backend", tree2, "--task", t2, *self.review_flags(t2, tree2, reviewer="rev-t2b"))
        land2 = self.call("gate", "land", "backend", tree2, "--task", t2)
        self.assertEqual(land2["sha"], sha2)
        self.call("task", "complete", t2, "--rev", str(self.call("task", "show", t2)["rev"]))

        # 4) T1 & T2 均 done 后 T3 自动进入 ready，建工作树天然继承 T1+T2 提交并合入收尾
        dag_unlocked = self.call("plan", "show", plan_id)["dag_summary"]
        self.assertEqual(dag_unlocked["done"], 2)
        self.assertEqual(dag_unlocked["ready"], [t3])
        self.assertEqual(dag_unlocked["blocked"], [])
        self.assertEqual([x["id"] for x in self.call("task", "list", "--ready")["items"]], [t3])

        self.call("worktree", "add", "backend", "feat-t3", "--task", t3)
        tree3 = self.root / "trees/demo-backend-core/feat-t3"
        self.assertEqual(self.git(tree3, "rev-parse", "HEAD"), sha2)
        self.assertTrue((tree3 / "mod_t1.py").is_file() and (tree3 / "mod_t2.py").is_file())
        (tree3 / "mod_t3.py").write_text("from mod_t1 import T1\nfrom mod_t2 import T2\n", encoding="utf-8")
        self.git(tree3, "add", "mod_t3.py")
        self.git(tree3, "commit", "-qm", "feat: t3 integrate")
        sha3 = self.git(tree3, "rev-parse", "HEAD")
        self.call("gate", "run", "backend", tree3, "--task", t3, *self.review_flags(t3, tree3, reviewer="rev-t3"))
        land3 = self.call("gate", "land", "backend", tree3, "--task", t3)
        self.assertEqual(land3["sha"], sha3)
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/auto-dev"), sha3)
        self.call("task", "complete", t3, "--rev", str(self.call("task", "show", t3)["rev"]))

        dag_done = self.call("plan", "show", plan_id)["dag_summary"]
        self.assertTrue(dag_done["all_done"])
        self.assertEqual(dag_done["done"], 3)
        self.assertFalse(dag_done["escalation_needed"])

        # 5) T4 -> T5：上游触发盲审熔断（max_rework_rounds=1）后 escalation_needed=true、impacted_downstream_count=1、T5 冻结
        plan2_id = self._confirmed_plan("熔断急刹验证方案")
        t4 = self.task("--link", plan2_id, title="T4 触发熔断")["id"]
        t5 = self.task("--link", plan2_id, "--depends-on", t4, title="T5 下游冻结")["id"]
        self.call("worktree", "add", "backend", "feat-t4", "--task", t4)
        tree4 = self.root / "trees/demo-backend-core/feat-t4"
        (tree4 / "mod_t4.py").write_text("x = 1\n", encoding="utf-8")
        self.git(tree4, "add", "mod_t4.py")
        self.git(tree4, "commit", "-qm", "feat: t4")
        ctx4 = self.call("context", "--task", t4, "--tree", tree4)
        b4 = ctx4["review_target"]["binding_id"]
        self.call("gate", "run", "backend", tree4, "--task", t4,
                  "--review", "blocked", "--reviewer", "rev-fuse", "--review-of", b4)

        dash_fused = self.call("dashboard")
        self.assertTrue(dash_fused["dag"]["escalation_needed"])
        stalled_t4 = next(x for x in dash_fused["dag"]["stalled_tasks"] if x["id"] == t4)
        self.assertIn("rework_limit_fused", stalled_t4["stall_reasons"])
        self.assertEqual(stalled_t4["impacted_downstream_count"], 1)
        self.assertTrue(bool(stalled_t4["blocker"]))

        plan2_dag = self.call("plan", "show", plan2_id)["dag_summary"]
        self.assertTrue(plan2_dag["escalation_needed"])
        self.assertEqual(plan2_dag["stalled"], [t4])
        self.assertEqual(plan2_dag["blocked"], [t5])
        self.assertEqual(plan2_dag["ready"], [])

        # T5 保持冻结，ready 队列为空
        self.assertEqual(self.call("task", "list", "--ready")["items"], [])
        err_t5 = self.invoke("worktree", "add", "backend", "feat-t5", "--task", t5, code=4, error="INCOMPLETE")
        self.assertEqual(err_t5["error"]["reason"], "UPSTREAM_UNFINISHED")

    def test_edge_cases_diamond_parse_combined_link_media_pack_and_cancelled_pruning(self):
        # 1) parse_depends_on：大小写、去重、逗号空格混合与非法项边界
        id_a, id_b = "TASK-aaaaaaaaaaaa", "TASK-bbbbbbbbbbbb"
        self.assertEqual(dag.parse_depends_on([f"  {id_a} , {id_b} ", id_a]), [id_a, id_b])
        for bad in ("TASK-ABCDEF012345", f"{id_a},,{id_b}", "   ", [123]):
            with self.assertRaises(core.Error) as ctx:
                dag.parse_depends_on(bad)
            self.assertEqual(ctx.exception.code, "INVALID_INPUT")

        # 2) 菱形 DAG（A -> B, A -> C, B -> D, C -> D）绝不误报成环，doctor 零报错
        ta = self.task(title="菱形根 A")["id"]
        tb = self.task("--depends-on", ta, title="菱形左 B")["id"]
        tc = self.task("--depends-on", ta, title="菱形右 C")["id"]
        td = self.task("--depends-on", f" {tb} , {tc} , {tb} ", title="菱形汇聚 D")
        self.assertEqual(td["depends_on"], [tb, tc])
        self.call("doctor")

        # 3) _impacted_downstream_count 遇到中间 cancelled 节点不穿透计入下游活跃节点
        c1 = self.task(title="链头 C1")
        c2 = self.task("--depends-on", c1["id"], title="链中 C2")
        c3 = self.task("--depends-on", c2["id"], title="链尾 C3")
        self.call("task", "cancel", c2["id"], "--rev", str(c2["rev"]), "--reason", "中段取消断开链路")
        self.call("task", "advance", c1["id"], "--rev", str(c1["rev"]), "--blocker", "链头手动阻塞")
        dash_prune = self.call("dashboard")["dag"]
        stalled_by_id = {item["id"]: item for item in dash_prune["stalled_tasks"]}
        self.assertEqual(stalled_by_id[c1["id"]]["impacted_downstream_count"], 0)
        self.assertEqual(stalled_by_id[c3["id"]]["stall_reasons"], ["upstream_cancelled"])

        # 4) closed-loop 同条 link 命令同时传 --depends-on 与 --remove-depends-on 仍拦截正常上游解绑
        self._setup_closed_loop(target_branch="auto-dev", branch="feat-seed")
        cl1 = self.task(title="闭环上游 L1")
        cl_alt = self.task(title="闭环替换 L_ALT")
        cl2 = self.task("--depends-on", cl1["id"], title="闭环下游 L2")
        err_combo = self.invoke(
            "task", "link", cl2["id"], "--rev", str(cl2["rev"]),
            "--depends-on", cl_alt["id"], "--remove-depends-on", cl1["id"],
            code=2, error="FORBIDDEN",
        )
        self.assertEqual(err_combo["error"]["reason"], "CLOSED_LOOP_UNLINK_FORBIDDEN")
        self.invoke(
            "task", "link", cl2["id"], "--rev", str(cl2["rev"]),
            "--depends-on", cl1["id"], "--remove-depends-on", cl1["id"],
            code=2, error="INVALID_INPUT",
        )

        # 5) 非 coding Pack（media）下 task advance --stage 同样受不可绕过依赖门禁阻断
        if (ROOT / "packs/media/workflow.json").is_file():
            shutil.copytree(ROOT / "packs/media", self.root / "packs/media", dirs_exist_ok=True)
            self.call("init", "studio", "--pack", "media", "--no-repo")
            m1 = self.call("--work", "studio", "task", "create", "--title", "媒体上游初稿")
            m2 = self.call("--work", "studio", "task", "create", "--title", "媒体下游多平台", "--depends-on", m1["id"])
            err_media = self.invoke(
                "--work", "studio", "task", "advance", m2["id"], "--rev", str(m2["rev"]), "--stage", "reviewing",
                code=4, error="INCOMPLETE",
            )
            self.assertEqual(err_media["error"]["reason"], "UPSTREAM_UNFINISHED")
            # 非切阶段元信息更新不被阻断；人工解绑后允许推进阶段
            adv_m2 = self.call("--work", "studio", "task", "advance", m2["id"], "--rev", str(m2["rev"]), "--decision", "记录排版意见")
            unlinked_m2 = self.call("--work", "studio", "task", "link", m2["id"], "--rev", str(adv_m2["rev"]), "--remove-depends-on", m1["id"])
            moved_m2 = self.call("--work", "studio", "task", "advance", m2["id"], "--rev", str(unlinked_m2["rev"]), "--stage", "reviewing")
            self.assertEqual(moved_m2["status"], "reviewing")

    def test_plan_show_dag_summary_not_truncated_beyond_50_mixed_links(self):
        """回归验证 Bug #2：Plan 关联超过 50 条混合记录时，plan show.dag_summary 不受 referenced_by 前 50 条分页截断影响。"""
        plan_id = self._confirmed_plan("超 50 条混合关联不截断方案")
        # 先创建 4 个不同状态的 Task（时间较早，会被后续 55 条反馈挤出前 50 条混合反向引用）
        t_done = self.call("task", "create", "--repo", "backend", "--type", "review",
                           "--link", plan_id, "--title", "已完成任务", "--acceptance", "完成回归验证")
        self.call("task", "complete", t_done["id"], "--rev", str(t_done["rev"]), "--conclusion", "done")
        t_ready = self.call("task", "create", "--repo", "backend", "--type", "review",
                            "--link", plan_id, "--title", "就绪任务", "--acceptance", "就绪任务验收")
        t_blocked = self.call("task", "create", "--repo", "backend", "--type", "review",
                              "--link", plan_id, "--depends-on", t_ready["id"], "--title", "阻塞任务", "--acceptance", "阻塞任务验收")
        t_stalled = self.call("task", "create", "--repo", "backend", "--type", "review",
                              "--link", plan_id, "--title", "停机任务", "--acceptance", "停机任务验收")
        self.call("task", "advance", t_stalled["id"], "--rev", str(t_stalled["rev"]), "--blocker", "外部阻塞")

        # 批量写入 55 条更新的关联 feedback 记录，确保按 updated DESC 排序时把上述 4 个早期 Task 全部挤出前 50 条
        for i in range(55):
            self.call("feedback", "record", "--title", f"混合关联反馈 {i:02d}", "--link", plan_id)

        shown = self.call("plan", "show", plan_id)
        # referenced_by 保持 50 条上限（不含被挤出的早期 Task），但 dag_summary 必须 100% 精确统计全部 4 个 Task
        self.assertEqual(len(shown["referenced_by"]), 50)
        ref_task_ids = {r["id"] for r in shown["referenced_by"] if r["kind"] == "task"}
        self.assertEqual(ref_task_ids, set())

        ds = shown["dag_summary"]
        self.assertEqual(ds["total"], 4)
        self.assertEqual(ds["done"], 1)
        self.assertFalse(ds["all_done"])
        self.assertEqual(ds["ready"], [t_ready["id"]])
        self.assertEqual(ds["blocked"], [t_blocked["id"]])
        self.assertEqual(ds["stalled"], [t_stalled["id"]])
        self.assertTrue(ds["escalation_needed"])
        self.assertEqual({n["id"] for n in ds["nodes"]}, {t_done["id"], t_ready["id"], t_blocked["id"], t_stalled["id"]})

    def test_draft_plan_anti_jumping_guard_unlock_archived_and_review_isolation(self):
        """方案 A 全链路防抢跑回归：无 Plan 轻量单、draft Plan 拦截（coding & general）、confirm 解锁、archived 不阻塞、盲审零泄漏。"""
        # 1) 无 Plan 轻量单：不挂 Plan、无 depends_on -> 直接 ready，可正常 complete
        t_free = self.call("task", "create", "--repo", "backend", "--type", "review",
                           "--title", "无方案轻量单", "--acceptance", "直接复核")
        dash_free = self.call("dashboard")["dag"]
        self.assertEqual([x["id"] for x in dash_free["ready_tasks"]], [t_free["id"]])
        self.assertEqual([x["id"] for x in self.call("task", "list", "--ready")["items"]], [t_free["id"]])
        self.assertEqual(
            self.call("task", "complete", t_free["id"], "--rev", str(t_free["rev"]), "--conclusion", "轻量单已完成")["status"],
            "done",
        )

        # 2) coding 下关联 draft Plan 的 Task：DAG 归入 blocked（不 stall）、task show 透出 blocked_by、全链路硬拦截
        tree_seed = self._setup_closed_loop(target_branch="auto-dev", branch="feat-seed")
        draft_plan = self.call(
            "plan", "create", "--repo", "backend", "--title", "待拍板重构方案",
            data={"body": "## 阶段\n- T1 底座\n- T2 收敛"},
        )
        pid = draft_plan["id"]
        t1 = self.task("--link", pid, title="草稿方案子任务 T1")
        t2 = self.task("--link", pid, "--depends-on", t1["id"], title="草稿方案下游 T2")

        dash = self.call("dashboard")["dag"]
        self.assertEqual(dash["ready_tasks"], [])
        self.assertEqual(dash["stalled_tasks"], [])
        self.assertFalse(dash["escalation_needed"])
        blocked_map = {x["id"]: x for x in dash["blocked_tasks"]}
        self.assertEqual(set(blocked_map), {t1["id"], t2["id"]})
        self.assertEqual(
            blocked_map[t1["id"]]["blocked_by"],
            [{"id": pid, "title": "待拍板重构方案", "status": "draft", "reason": "plan_unconfirmed"}],
        )
        self.assertEqual([x["reason"] for x in blocked_map[t2["id"]]["blocked_by"]], ["pending", "plan_unconfirmed"])
        self.assertEqual(self.call("task", "list", "--ready")["items"], [])

        # task show（单条 & 批量）即使 depends_on 为空也透出 blocked_by；plan show.dag_summary 精确汇总
        show_t1 = self.call("task", "show", t1["id"])
        self.assertNotIn("depends_on", show_t1)
        self.assertEqual(show_t1["blocked_by"][0]["id"], pid)
        self.assertEqual(show_t1["blocked_by"][0]["reason"], "plan_unconfirmed")
        batch = self.call("task", "show", t1["id"], t2["id"])["items"]
        self.assertEqual(batch[0]["blocked_by"][0]["reason"], "plan_unconfirmed")

        plan_def = self.call("plan", "show", pid)
        self.assertEqual(plan_def["dag_summary"]["ready"], [])
        self.assertEqual(set(plan_def["dag_summary"]["blocked"]), {t1["id"], t2["id"]})
        self.assertEqual(plan_def["dag_summary"]["stalled"], [])
        self.assertFalse(plan_def["dag_summary"]["escalation_needed"])

        # task check 暴露 plan:<PLAN-ID>:plan_unconfirmed 缺口与清晰诊断
        chk1 = self.call("task", "check", t1["id"], code=4)
        self.assertFalse(chk1["ready"])
        self.assertIn(f"plan:{pid}:plan_unconfirmed", chk1["gaps"])
        self.assertEqual(chk1["blocked_by"][0]["id"], pid)
        diag1 = next(d for d in chk1["diagnostics"] if d["code"] == "plan_unconfirmed")
        self.assertEqual(diag1["target"], pid)
        self.assertIn(f"plan confirm {pid} --rev {draft_plan['rev']}", diag1["next_action"])
        act1 = next(a for a in chk1["next_actions"] if a["action"] == "confirm_plan")
        self.assertEqual(act1["target"], pid)
        self.assertIn(f"plan confirm {pid} --rev {draft_plan['rev']}", act1["cmd"])

        # 硬门禁拦截：worktree add / gate run / gate push / gate land / task advance --stage / task complete
        for op_args in (
            ("worktree", "add", "backend", "feat-draft-t1", "--task", t1["id"]),
            ("gate", "run", "backend", tree_seed, "--task", t1["id"], "--dry-run"),
            ("gate", "push", "backend", tree_seed, "--task", t1["id"], "--dry-run"),
            ("gate", "land", "backend", tree_seed, "--task", t1["id"], "--dry-run"),
            ("task", "advance", t1["id"], "--rev", str(t1["rev"]), "--stage", "observing"),
        ):
            err = self.invoke(*op_args, code=4, error="INCOMPLETE")
            self.assertEqual(err["error"]["reason"], "PLAN_UNCONFIRMED", op_args)
            self.assertEqual(err["error"]["blocked_by"][0]["id"], pid)

        # 混合阻塞（T2 同时被未完成上游 T1 与 draft Plan 阻塞）保持 reason=UPSTREAM_UNFINISHED 且列出全部阻塞项
        err_mix = self.invoke("worktree", "add", "backend", "feat-draft-t2", "--task", t2["id"], code=4, error="INCOMPLETE")
        self.assertEqual(err_mix["error"]["reason"], "UPSTREAM_UNFINISHED")
        self.assertEqual([b["reason"] for b in err_mix["error"]["blocked_by"]], ["pending", "plan_unconfirmed"])

        # 无 --stage 的元信息补充仍允许；task complete 硬拦截
        adv_t1 = self.call("task", "advance", t1["id"], "--rev", str(t1["rev"]), "--decision", "记录待拍板前提")
        err_comp = self.invoke("task", "complete", t1["id"], "--rev", str(adv_t1["rev"]), code=4, error="INCOMPLETE")
        self.assertIn(f"plan:{pid}:plan_unconfirmed", err_comp["error"]["gaps"])

        # 盲审视图物理隔离回归：关联 draft Plan 时 --view review 同样零泄漏
        plan_rev = self.call("plan", "show", pid, "--view", "review")
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, plan_rev)
        ctx_rev = self.call("context", "--task", t1["id"], "--view", "review")
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on", "siblings"):
            self.assertNotIn(forbidden, ctx_rev)
            self.assertNotIn(forbidden, ctx_rev["task"])

        # 3) plan confirm 解锁：T1 瞬间进入 ready_tasks 与 task list --ready，T2 仍因 T1 未完成保持 blocked
        self.call("plan", "confirm", pid, "--rev", str(draft_plan["rev"]))
        dash_after = self.call("dashboard")["dag"]
        self.assertEqual([x["id"] for x in dash_after["ready_tasks"]], [t1["id"]])
        self.assertEqual([x["id"] for x in dash_after["blocked_tasks"]], [t2["id"]])
        self.assertEqual([b["reason"] for b in dash_after["blocked_tasks"][0]["blocked_by"]], ["pending"])
        self.assertEqual([x["id"] for x in self.call("task", "list", "--ready")["items"]], [t1["id"]])
        self.assertNotIn("blocked_by", self.call("task", "show", t1["id"]))

        # 4) archived Plan 不阻塞：历史关联已归档方案的任务不触发 plan_unconfirmed
        p_arch = self.call("plan", "create", "--repo", "backend", "--title", "已归档历史方案",
                           data={"body": "## 归档测试"})
        self.call("plan", "confirm", p_arch["id"], "--rev", str(p_arch["rev"]))
        t_arch = self.call("task", "create", "--repo", "backend", "--type", "review",
                           "--link", p_arch["id"], "--title", "归档方案关联任务", "--acceptance", "完成核对")
        # 将方案标记为 archived 模拟已归档方案上的历史任务（同时兼容带 @<ver> 后缀与不存在的 PLAN-* ID 不误杀）
        p_file = self.home / "plans" / f"{p_arch['id']}.md"
        raw_p = p_file.read_text(encoding="utf-8")
        hp, sp, bp = raw_p.partition("\n---\n")
        mp = json.loads(hp[4:])
        mp["status"] = "archived"
        p_file.write_text("---\n" + json.dumps(mp, ensure_ascii=False, sort_keys=True) + sp + bp, encoding="utf-8")
        ready_with_arch = {x["id"] for x in self.call("task", "list", "--ready")["items"]}
        self.assertIn(t_arch["id"], ready_with_arch)
        chk_arch = self.call("task", "check", t_arch["id"], code=4)
        self.assertNotIn(f"plan:{p_arch['id']}:plan_unconfirmed", chk_arch["gaps"])
        self.assertNotIn("blocked_by", chk_arch)
        done_arch = self.call("task", "complete", t_arch["id"], "--rev", str(t_arch["rev"]), "--conclusion", "归档方案不阻塞")
        self.assertEqual(done_arch["status"], "done")

        # 5) general Pack 下全链路验证：draft 拦截 -> plan confirm 解锁 T1 -> T1 complete 解锁 T2 -> T2 complete
        if (ROOT / "packs/general/workflow.json").is_file():
            shutil.copytree(ROOT / "packs/general", self.root / "packs/general", dirs_exist_ok=True)
            self.call("init", "study-dag", "--pack", "general", "--no-repo")
            gp = self.call("--work", "study-dag", "plan", "create", "--title", "通用研究路线",
                           data={"body": "## 路线\n- 阶段 1\n- 阶段 2"})
            gt1 = self.call("--work", "study-dag", "task", "create", "--title", "研究任务 T1", "--link", gp["id"])
            gt2 = self.call("--work", "study-dag", "task", "create", "--title", "研究任务 T2",
                            "--link", gp["id"], "--depends-on", gt1["id"])
            gd0 = self.call("--work", "study-dag", "dashboard")["dag"]
            self.assertEqual(gd0["ready_tasks"], [])
            self.assertEqual(gd0["stalled_tasks"], [])
            self.assertFalse(gd0["escalation_needed"])
            self.assertEqual({x["id"] for x in gd0["blocked_tasks"]}, {gt1["id"], gt2["id"]})
            self.assertEqual(self.call("--work", "study-dag", "task", "list", "--ready")["items"], [])
            g_chk = self.call("--work", "study-dag", "task", "check", gt1["id"], code=4)
            self.assertIn(f"plan:{gp['id']}:plan_unconfirmed", g_chk["gaps"])
            err_g_comp = self.invoke(
                "--work", "study-dag", "task", "complete", gt1["id"], "--rev", str(gt1["rev"]),
                "--conclusion", "尝试抢跑结案", code=4, error="INCOMPLETE",
            )
            self.assertIn(f"plan:{gp['id']}:plan_unconfirmed", err_g_comp["error"]["gaps"])

            # confirm 后 T1 立即 ready，T2 仍等 T1
            self.call("--work", "study-dag", "plan", "confirm", gp["id"], "--rev", str(gp["rev"]))
            self.assertEqual([x["id"] for x in self.call("--work", "study-dag", "task", "list", "--ready")["items"]], [gt1["id"]])
            gd1 = self.call("--work", "study-dag", "dashboard")["dag"]
            self.assertEqual([x["id"] for x in gd1["ready_tasks"]], [gt1["id"]])
            self.assertEqual([x["id"] for x in gd1["blocked_tasks"]], [gt2["id"]])
            self.assertEqual(gd1["blocked_tasks"][0]["blocked_by"][0]["reason"], "pending")

            # T1 完成后 T2 自动解锁并顺利结案
            self.call("--work", "study-dag", "task", "complete", gt1["id"], "--rev", str(gt1["rev"]), "--conclusion", "T1 完成")
            self.assertEqual([x["id"] for x in self.call("--work", "study-dag", "task", "list", "--ready")["items"]], [gt2["id"]])
            done_gt2 = self.call("--work", "study-dag", "task", "complete", gt2["id"], "--rev", str(gt2["rev"]), "--conclusion", "T2 完成")
            self.assertEqual(done_gt2["status"], "done")

    def test_dag_topological_ascending_order_and_plan_progress_summary(self):
        """V2.2 回归：summarize_dag / summarize_plan_dag 严格按 DAG 拓扑正序输出，dashboard 零 N+1 透出 plan.dag_progress 与 created。"""
        p1 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 1：核心底座",
                       data={"body": "## 阶段 1\n- T1..T5"})
        self.call("plan", "confirm", p1["id"], "--rev", str(p1["rev"]))
        p2 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 2：预训练微调",
                       data={"body": "## 阶段 2\n- T6..T8"})
        p3 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 3：对齐评测",
                       data={"body": "## 阶段 3\n- T9..T11"})

        def mk_task(title, plan_id, dep=None):
            argv = ["task", "create", "--repo", "backend", "--type", "review",
                    "--title", title, "--acceptance", f"完成 {title}", "--link", plan_id]
            if dep:
                argv.extend(["--depends-on", dep])
            return self.call(*argv)

        t1 = mk_task("T1 分词与词表", p1["id"])
        t2 = mk_task("T2 吃透 Causal Self-Attention", p1["id"], t1["id"])
        t3 = mk_task("T3 Transformer Block", p1["id"], t2["id"])
        t4 = mk_task("T4 完整前向与采样", p1["id"], t3["id"])
        t5 = mk_task("T5 训练循环与验收", p1["id"], t4["id"])
        self.call("task", "complete", t1["id"], "--rev", str(t1["rev"]), "--conclusion", "T1 已完成")

        t6 = mk_task("T6 数据管线", p2["id"])
        t7 = mk_task("T7 分布式训练", p2["id"], t6["id"])
        t8 = mk_task("T8 监控收敛", p2["id"], t7["id"])

        t9 = mk_task("T9 SFT 指令微调", p3["id"])
        t10 = mk_task("T10 偏好对齐", p3["id"], t9["id"])
        t11 = mk_task("T11 综合基准评测", p3["id"], t10["id"])

        # 刻意最后更新较晚节点（T11 / T5 / T3），验证输出绝不因 updated DESC 倒序
        self.call("task", "advance", t3["id"], "--rev", str(t3["rev"]), "--decision", "晚更新 T3")
        self.call("task", "advance", t5["id"], "--rev", str(t5["rev"]), "--decision", "晚更新 T5")
        self.call("task", "advance", t11["id"], "--rev", str(t11["rev"]), "--decision", "晚更新 T11")

        # 1) plan show.dag_summary.nodes 严格按 T1 → T2 → T3 → T4 → T5 正序，含 dag_state
        p1_show = self.call("plan", "show", p1["id"])
        ds1 = p1_show["dag_summary"]
        self.assertEqual([n["id"] for n in ds1["nodes"]], [t1["id"], t2["id"], t3["id"], t4["id"], t5["id"]])
        self.assertEqual([n["dag_state"] for n in ds1["nodes"]], ["done", "ready", "blocked", "blocked", "blocked"])
        self.assertEqual(ds1["ready"], [t2["id"]])
        self.assertEqual(ds1["blocked"], [t3["id"], t4["id"], t5["id"]])

        # 2) dashboard.dag 严格拓扑正序 + plan_ids，且 dashboard.plan.items 附带 created 与 dag_progress
        dash = self.call("dashboard")
        self.assertEqual([x["id"] for x in dash["dag"]["ready_tasks"]], [t2["id"]])
        self.assertEqual(dash["dag"]["ready_tasks"][0]["plan_ids"], [p1["id"]])
        self.assertEqual(
            [x["id"] for x in dash["dag"]["blocked_tasks"]],
            [t3["id"], t4["id"], t5["id"], t6["id"], t7["id"], t8["id"], t9["id"], t10["id"], t11["id"]],
        )
        self.assertEqual(dash["dag"]["blocked_tasks"][0]["plan_ids"], [p1["id"]])

        plans_by_id = {p["id"]: p for p in dash["plan"]["items"]}
        self.assertTrue(plans_by_id[p1["id"]].get("created"))
        self.assertEqual(
            plans_by_id[p1["id"]]["dag_progress"],
            {
                "total": 5, "done": 1, "ready": 1, "blocked": 3, "stalled": 0,
                "current": {"id": t2["id"], "title": "T2 吃透 Causal Self-Attention"},
            },
        )
        self.assertEqual(
            plans_by_id[p2["id"]]["dag_progress"],
            {"total": 3, "done": 0, "ready": 0, "blocked": 3, "stalled": 0, "current": None},
        )
        self.assertEqual(
            plans_by_id[p3["id"]]["dag_progress"],
            {"total": 3, "done": 0, "ready": 0, "blocked": 3, "stalled": 0, "current": None},
        )

        # 3) 即使下游子任务先于上游父任务创建（child.created < parent.created），拓扑序仍保证上游在前
        p_inv = self.call("plan", "create", "--repo", "backend", "--title", "逆序创建依赖测试",
                          data={"body": "## 测试"})
        self.call("plan", "confirm", p_inv["id"], "--rev", str(p_inv["rev"]))
        t_child = mk_task("下游先创建", p_inv["id"])
        t_parent = mk_task("上游后创建", p_inv["id"])
        self.call("task", "link", t_child["id"], "--rev", str(t_child["rev"]), "--depends-on", t_parent["id"])
        inv_nodes = self.call("plan", "show", p_inv["id"])["dag_summary"]["nodes"]
        self.assertEqual([n["id"] for n in inv_nodes], [t_parent["id"], t_child["id"]])
        self.assertEqual([n["dag_state"] for n in inv_nodes], ["ready", "blocked"])

        # 4) 盲审视图零泄漏
        p1_rev = self.call("plan", "show", p1["id"], "--view", "review")
        for forbidden in ("dag_summary", "dag_progress", "dag_state"):
            self.assertNotIn(forbidden, p1_rev)


if __name__ == "__main__":
    unittest.main()
