"""WorkHub Cockpit 本地驾驶舱 UI V2.2（scripts/wf_ui.py + scripts/ui/* + ./wf ui）黑盒运行态 HTTP 端到端回归测试。"""
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from test_workflow_cli import CLI, SAMPLE
from workflow import mcp_tools
import wf_ui


class WfUiBlackBoxTests(CLI):
    def setUp(self):
        super().setUp()
        self.server = wf_ui.CockpitServer(
            ("127.0.0.1", 0), repo_root=self.root, default_work="demo",
        )
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.token = self.server.csrf_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def _http(self, method, path, *, body=None, headers=None):
        raw = None
        req_headers = dict(headers or {})
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                raw = bytes(body)
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
        req = Request(self.base_url + path, data=raw, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
        except HTTPError as err:
            try:
                return err.code, dict(err.headers.items()), err.read().decode("utf-8")
            finally:
                err.close()

    def _new_review_task(self, title, *, links=(), depends_on=()):
        argv = ["task", "create", "--repo", "backend", "--type", "review", "--title", title, "--acceptance", f"完成 {title}"]
        for lnk in links:
            argv.extend(["--link", lnk])
        for dep in depends_on:
            argv.extend(["--depends-on", dep])
        return self.call(*argv)

    def test_index_html_static_assets_csp_light_theme_and_no_external_cdn(self):
        status, headers, html_text = self._http("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)

        m = re.search(r'<meta name="wf-csrf" content="([^"]+)">', html_text)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), self.token)
        self.assertIn("<title>WorkHub Cockpit</title>", html_text)
        self.assertIn("WorkHub Cockpit", html_text)
        self.assertIn('href="/static/app.css"', html_text)
        self.assertIn('src="/static/app.js"', html_text)
        self.assertNotIn("<style", html_text)

        # 静态资源白名单路由：200 + nosniff + no-store + 合适 Content-Type
        st_css, hdr_css, css_text = self._http("GET", "/static/app.css")
        self.assertEqual(st_css, 200)
        self.assertIn("text/css", hdr_css.get("Content-Type", ""))
        self.assertEqual(hdr_css.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdr_css.get("Cache-Control"), "no-store")
        self.assertIn("#F6F7FA", css_text)
        self.assertIn("#FFFFFF", css_text)
        self.assertIn("#2563EB", css_text)
        self.assertNotIn("#090A0D", css_text)

        st_js, hdr_js, js_text = self._http("GET", "/static/app.js")
        self.assertEqual(st_js, 200)
        self.assertIn("application/javascript", hdr_js.get("Content-Type", ""))
        self.assertEqual(hdr_js.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdr_js.get("Cache-Control"), "no-store")

        # 路径穿越与非白名单静态路径一律 404
        for bad_static in (
            "/static/../wf_ui.py",
            "/static/%2e%2e/wf_ui.py",
            "/static/index.html",
            "/static/unknown.js",
        ):
            st_bad, _, _ = self._http("GET", bad_static)
            self.assertEqual(st_bad, 404, bad_static)

        # 零外部 CDN / 零 innerHTML / 零原生 <select> / 零调试字样
        for blob in (html_text, css_text, js_text):
            self.assertNotIn("http://", blob)
            self.assertNotIn("https://", blob)
            self.assertNotIn("innerHTML", blob)
            self.assertNotIn("<select", blob)
            self.assertNotIn("POST /api/", blob)

        # 关键 DOM 结构（含 Ideas/Issues、草稿低噪区、批注筛选与抽屉返回栈）
        for dom_id in (
            'id="workNav"', 'id="fbModalMask"', 'id="drawerMask"', 'id="drawerBack"',
            'id="selBubble"', 'id="fbQuoteBox"', 'id="secFeedback"', 'id="navFbCount"',
            'id="secIdeas"', 'id="secIssues"', 'id="fbFilterOpen"', 'id="fbFilterAll"',
            'id="secDraftPlans"', 'id="listDraftPlans"',
        ):
            self.assertIn(dom_id, html_text)
        self.assertIn("当前可执行", js_text)
        self.assertIn("任务进度链", js_text)
        self.assertNotIn("draft_plans", js_text)
        self.assertIn(r'replace(/\r\n/g, "\n")', js_text)
        # 批注页加载不得用前 50 条局部计数覆盖侧栏全局 open_feedback_count
        m_fb = re.search(r"async function loadFeedbackView\(\)\s*\{.*?\n  \}", js_text, re.S)
        self.assertIsNotNone(m_fb)
        self.assertNotIn("navFbCount", m_fb.group(0))

    def test_read_apis_works_overview_fixed_calls_and_record_with_dag(self):
        draft_plan = self.call("plan", "create", "--repo", "backend", "--title", "待确认草稿方案",
                               data={"body": "## 目标\n- 测试草稿"})
        conf_plan = self.call("plan", "create", "--repo", "backend", "--title", "已确认执行方案",
                              data={"body": "## 阶段\n- 切片 1"})
        self.call("plan", "confirm", conf_plan["id"], "--rev", str(conf_plan["rev"]))

        t1 = self._new_review_task("就绪任务 T1", links=[conf_plan["id"]])
        t2 = self._new_review_task("阻塞任务 T2", links=[conf_plan["id"]], depends_on=[t1["id"]])
        t_obs = self._new_review_task("终审观察任务")
        self.call("task", "advance", t_obs["id"], "--rev", str(t_obs["rev"]), "--stage", "observing")
        t_done = self._new_review_task("已完成任务")
        self.call("task", "complete", t_done["id"], "--rev", str(t_done["rev"]), "--conclusion", "已交付")

        # 1) GET /api/works
        st_w, _, body_w = self._http("GET", "/api/works")
        self.assertEqual(st_w, 200)
        works_data = json.loads(body_w)
        self.assertTrue(works_data["ok"])
        self.assertEqual([w["name"] for w in works_data["works"]], ["demo"])

        # 2a) 常规场景 GET /api/overview 严格 <=3 次（实际 2 次），并零额外调用派生 pending_signoff
        with patch.object(wf_ui, "run_wf", wraps=wf_ui.run_wf) as spy_norm:
            st_n, _, body_n = self._http("GET", "/api/overview?work=demo")
            self.assertLessEqual(spy_norm.call_count, 3, f"常规 overview 触发了 {spy_norm.call_count} 次 ./wf 调用")
        self.assertEqual(st_n, 200)
        ov_n = json.loads(body_n)
        self.assertNotIn("draft_plans", ov_n["attention"])
        self.assertIn(t_obs["id"], {x["id"] for x in ov_n["attention"]["pending_signoff"]})
        self.assertNotIn(t1["id"], {x["id"] for x in ov_n["attention"]["pending_signoff"]})
        self.assertEqual([p["id"] for p in ov_n["plans"]], [draft_plan["id"], conf_plan["id"]])
        conf_ov = next(p for p in ov_n["plans"] if p["id"] == conf_plan["id"])
        self.assertEqual(
            conf_ov["dag_progress"],
            {
                "total": 2, "done": 0, "ready": 1, "blocked": 1, "stalled": 0,
                "current": {"id": t1["id"], "title": "就绪任务 T1"},
            },
        )

        # 2b) >20 活跃方案时按 draft/confirmed 拉全（<=4 次 O(1) 调用），绝不触发 N+1 风暴
        extra_plans = [
            self.call("plan", "create", "--repo", "backend", "--title", f"并行方案 {i:02d}",
                      data={"body": f"## 切片 {i:02d}"})
            for i in range(21)
        ]
        with patch.object(wf_ui, "run_wf", wraps=wf_ui.run_wf) as spy_wf:
            st_o, _, body_o = self._http("GET", "/api/overview?work=demo")
            self.assertLessEqual(spy_wf.call_count, 4, f"overview 触发了 {spy_wf.call_count} 次 ./wf 调用")
        self.assertEqual(st_o, 200)
        ov = json.loads(body_o)
        self.assertTrue(ov["ok"])
        self.assertFalse(ov["escalation_needed"])
        self.assertEqual({x["id"] for x in ov["dag"]["ready_tasks"]}, {t1["id"], t_obs["id"]})
        self.assertEqual([x["id"] for x in ov["dag"]["blocked_tasks"]], [t2["id"]])
        self.assertNotIn("acceptance_issues", ov["attention"])
        self.assertNotIn("draft_plans", ov["attention"])
        self.assertEqual(len(ov["plans"]), 2 + len(extra_plans))
        self.assertEqual([p["id"] for p in ov["plans"][:2]], [draft_plan["id"], conf_plan["id"]])
        self.assertEqual([d["id"] for d in ov["done_tasks"]], [t_done["id"]])

        # 2c) 写入 105 条更新的 archived 方案后，旧 draft/confirmed 方案绝不被前 100 条混合分页遮蔽
        plans_dir = self.home / "plans"
        for i in range(105):
            pid = f"PLAN-arch{i:08x}"
            meta = {
                "_requests": {}, "created": f"2099-01-01T00:00:{i % 60:02d}+00:00",
                "id": pid, "kind": "plan", "links": [], "reason": "历史归档",
                "repos": ["backend"], "rev": 2, "schema": 1, "status": "archived",
                "title": f"已归档历史方案 {i:03d}", "updated": f"2099-01-02T{i // 60:02d}:{i % 60:02d}:00+00:00",
                "version": 1, "versions": [{"body": "归档正文", "published": "2099-01-01T00:00:00+00:00", "title": f"已归档历史方案 {i:03d}", "version": 1}],
            }
            (plans_dir / f"{pid}.md").write_text("---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True) + "\n---\n归档正文\n", encoding="utf-8")
        with patch.object(wf_ui, "run_wf", wraps=wf_ui.run_wf) as spy_wf2:
            st_o2, _, body_o2 = self._http("GET", "/api/overview?work=demo")
            self.assertLessEqual(spy_wf2.call_count, 4, f"含 105 归档方案时 overview 触发了 {spy_wf2.call_count} 次 ./wf 调用")
        self.assertEqual(st_o2, 200)
        ov2 = json.loads(body_o2)
        plan_ids_2 = {p["id"] for p in ov2["plans"]}
        self.assertEqual(len(plan_ids_2), 2 + len(extra_plans))
        self.assertIn(draft_plan["id"], plan_ids_2)
        self.assertIn(conf_plan["id"], plan_ids_2)
        self.assertNotIn("draft_plans", ov2["attention"])
        self.assertTrue(all(p["status"] != "archived" for p in ov2["plans"]))

        # 3) GET /api/record：按需单次拉取 Task / Plan 详情，Plan 抽屉带出严格拓扑正序的 dag_summary.nodes
        st_rt, _, body_rt = self._http("GET", f"/api/record?work=demo&kind=task&id={t1['id']}")
        self.assertEqual(st_rt, 200)
        rt = json.loads(body_rt)
        self.assertEqual(rt["record"]["id"], t1["id"])

        st_rp, _, body_rp = self._http("GET", f"/api/record?work=demo&kind=plan&id={conf_plan['id']}")
        self.assertEqual(st_rp, 200)
        rp = json.loads(body_rp)
        self.assertEqual(rp["record"]["id"], conf_plan["id"])
        self.assertEqual(rp["record"]["dag_summary"]["total"], 2)
        self.assertEqual([n["id"] for n in rp["record"]["dag_summary"]["nodes"]], [t1["id"], t2["id"]])
        self.assertEqual([n["dag_state"] for n in rp["record"]["dag_summary"]["nodes"]], ["ready", "blocked"])
        self.assertEqual(rp["record"]["dag_summary"]["nodes"][1]["depends_on"], [t1["id"]])

    def test_v22_plan_centric_overview_ordering_progress_and_chain(self):
        """V2.2 端到端回归：1 主线 confirmed Plan (T1 DONE → T2 READY → T3..T5 BLOCKED) + 3 草稿 Plan（阶段 2→3→4）正序与进度汇总。"""
        p1 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 1：手写 GPT 主线",
                       data={"body": "## 阶段 1\n- 从零实现 GPT"})
        self.call("plan", "confirm", p1["id"], "--rev", str(p1["rev"]))
        p2 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 2：分布式预训练",
                       data={"body": "## 阶段 2\n- DDP 与混合精度"})
        p3 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 3：后训练与对齐",
                       data={"body": "## 阶段 3\n- SFT 与 DPO"})
        p4 = self.call("plan", "create", "--repo", "backend", "--title", "阶段 4：推理与部署",
                       data={"body": "## 阶段 4\n- KV Cache 与量化"})

        t1 = self._new_review_task("T1 BPE 分词与数据加载", links=[p1["id"]])
        t2 = self._new_review_task("T2 吃透 Causal Self-Attention", links=[p1["id"]], depends_on=[t1["id"]])
        t3 = self._new_review_task("T3 搭建完整 Transformer Block", links=[p1["id"]], depends_on=[t2["id"]])
        t4 = self._new_review_task("T4 前向推理与文本生成", links=[p1["id"]], depends_on=[t3["id"]])
        t5 = self._new_review_task("T5 训练脚本与 Loss 收敛", links=[p1["id"]], depends_on=[t4["id"]])
        self.call("task", "complete", t1["id"], "--rev", str(t1["rev"]), "--conclusion", "已完成分词器")

        t6 = self._new_review_task("T6 DDP 数据并行", links=[p2["id"]])
        t7 = self._new_review_task("T7 混合精度训练", links=[p2["id"]], depends_on=[t6["id"]])
        t8 = self._new_review_task("T8 SFT 指令微调", links=[p3["id"]])
        t9 = self._new_review_task("T9 偏好对齐训练", links=[p3["id"]], depends_on=[t8["id"]])
        t10 = self._new_review_task("T10 KV Cache 加速", links=[p4["id"]])
        t11 = self._new_review_task("T11 量化与吞吐基准", links=[p4["id"]], depends_on=[t10["id"]])

        # 晚修订阶段 4 与 T11 / T3，确保正序不受 updated DESC 干扰
        self.call("plan", "revise", p4["id"], "--rev", str(p4["rev"]), data={"body": "## 阶段 4\n- KV Cache + INT4 量化"})
        self.call("task", "advance", t11["id"], "--rev", str(t11["rev"]), "--decision", "晚更新 T11")
        self.call("task", "advance", t3["id"], "--rev", str(t3["rev"]), "--decision", "晚更新 T3")

        with patch.object(wf_ui, "run_wf", wraps=wf_ui.run_wf) as spy:
            st_ov, _, body_ov = self._http("GET", "/api/overview?work=demo")
            self.assertLessEqual(spy.call_count, 3)
        self.assertEqual(st_ov, 200, body_ov)
        ov = json.loads(body_ov)

        # 1) plans 按 created 正序：阶段 1 → 阶段 2 → 阶段 3 → 阶段 4
        self.assertEqual([p["id"] for p in ov["plans"]], [p1["id"], p2["id"], p3["id"], p4["id"]])
        self.assertEqual(
            ov["plans"][0]["dag_progress"],
            {
                "total": 5, "done": 1, "ready": 1, "blocked": 3, "stalled": 0,
                "current": {"id": t2["id"], "title": "T2 吃透 Causal Self-Attention"},
            },
        )
        self.assertEqual(ov["plans"][1]["dag_progress"]["total"], 2)
        self.assertEqual(ov["plans"][2]["dag_progress"]["total"], 2)
        self.assertEqual(ov["plans"][3]["dag_progress"]["total"], 2)

        # 2) attention 仅包含真异常，不混入 draft_plans
        self.assertEqual(ov["attention"], {"stalled_tasks": [], "pending_signoff": []})

        # 3) DAG 队列严格正序，且带 plan_ids（无独立任务）
        self.assertEqual([t["id"] for t in ov["dag"]["ready_tasks"]], [t2["id"]])
        self.assertEqual(ov["dag"]["ready_tasks"][0]["plan_ids"], [p1["id"]])
        self.assertEqual(
            [t["id"] for t in ov["dag"]["blocked_tasks"]],
            [t3["id"], t4["id"], t5["id"], t6["id"], t7["id"], t8["id"], t9["id"], t10["id"], t11["id"]],
        )
        self.assertTrue(all(t.get("plan_ids") for t in ov["dag"]["blocked_tasks"]))
        self.assertEqual([t["id"] for t in ov["done_tasks"]], [t1["id"]])

        # 4) Plan 抽屉详情返回完整进度链（含 DONE，严格 T1 → T5 正序）
        st_p1, _, body_p1 = self._http("GET", f"/api/record?work=demo&kind=plan&id={p1['id']}")
        self.assertEqual(st_p1, 200, body_p1)
        p1_nodes = json.loads(body_p1)["record"]["dag_summary"]["nodes"]
        self.assertEqual([n["id"] for n in p1_nodes], [t1["id"], t2["id"], t3["id"], t4["id"], t5["id"]])
        self.assertEqual([n["dag_state"] for n in p1_nodes], ["done", "ready", "blocked", "blocked", "blocked"])

    def test_task_check_and_controlled_signoff_api(self):
        auth_headers = {"X-WF-Token": self.token, "Origin": self.base_url}
        self.enable_human_signoff()
        case_ref = self.case()
        task_id = self.gated_task(case_ref)

        # 1) 未补齐 verify 证据前：/api/task-check 返回 200 + blocked + can_signoff=False
        st_chk1, _, body_chk1 = self._http("GET", f"/api/task-check?work=demo&id={task_id}")
        self.assertEqual(st_chk1, 200, body_chk1)
        chk1 = json.loads(body_chk1)
        self.assertTrue(chk1["ok"])
        self.assertFalse(chk1["check"]["ready"])
        self.assertEqual(chk1["signoff"]["status"], "blocked")
        self.assertFalse(chk1["signoff"]["can_signoff"])
        self.assertIsNone(chk1["check"]["review_digest"])

        # 2) 非法 task-check 参数 -> 400
        for bad_tc in (
            f"/api/task-check?work=../etc&id={task_id}",
            "/api/task-check?work=demo&id=PLAN-0123456789ab",
            "/api/task-check?work=demo&id=../../etc/passwd",
        ):
            st_bad, _, _ = self._http("GET", bad_tc)
            self.assertEqual(st_bad, 400, bad_tc)

        # 3) 补齐 verify 证据后：/api/task-check 暴露 review_digest 且仅剩人工签收缺口 -> can_signoff=True
        self.call("verify", "record", "--task", task_id, "--case", case_ref, data={"samples": {case_ref: SAMPLE}})
        st_chk2, _, body_chk2 = self._http("GET", f"/api/task-check?work=demo&id={task_id}")
        self.assertEqual(st_chk2, 200, body_chk2)
        chk2 = json.loads(body_chk2)
        self.assertFalse(chk2["check"]["ready"])
        self.assertEqual(chk2["check"]["gaps"], [case_ref + ":needs_confirmation"])
        self.assertEqual(chk2["signoff"]["status"], "ready_to_signoff")
        self.assertTrue(chk2["signoff"]["can_signoff"])
        digest = chk2["check"]["review_digest"]
        rev = chk2["check"]["rev"]
        self.assertTrue(digest and len(digest) == 64)

        # 4) task-signoff 参数缺失/非法/多余字段/布尔 rev 均拒绝 400；错误摘要返回 409 CONFLICT
        for bad_payload in (
            {"work": "demo", "id": task_id, "rev": rev},
            {"work": "demo", "id": task_id, "rev": True, "digest": digest},
            {"work": "demo", "id": "PLAN-0123456789ab", "rev": rev, "digest": digest},
            {"work": "demo", "id": task_id, "rev": rev, "digest": "bad"},
            {"work": "demo", "id": task_id, "rev": rev, "digest": digest, "extra": 1},
        ):
            st_b, _, _ = self._http("POST", "/api/action/task-signoff", body=bad_payload, headers=auth_headers)
            self.assertEqual(st_b, 400, bad_payload)

        st_mismatch, _, _ = self._http(
            "POST", "/api/action/task-signoff",
            body={"work": "demo", "id": task_id, "rev": rev, "digest": "0" * 64},
            headers=auth_headers,
        )
        self.assertEqual(st_mismatch, 409)

        # 5) 合法签收成功 -> 再调 /api/task-check 显示 ready=True + status=signed + can_signoff=False
        st_ok, _, body_ok = self._http(
            "POST", "/api/action/task-signoff",
            body={"work": "demo", "id": task_id, "rev": rev, "digest": digest},
            headers=auth_headers,
        )
        self.assertEqual(st_ok, 200, body_ok)
        self.assertTrue(json.loads(body_ok)["result"]["signed"])

        st_chk3, _, body_chk3 = self._http("GET", f"/api/task-check?work=demo&id={task_id}")
        self.assertEqual(st_chk3, 200, body_chk3)
        chk3 = json.loads(body_chk3)
        self.assertTrue(chk3["check"]["ready"])
        self.assertEqual(chk3["check"]["gaps"], [])
        self.assertEqual(chk3["signoff"]["status"], "signed")
        self.assertFalse(chk3["signoff"]["can_signoff"])

    def test_record_drilldown_kinds_and_readonly_records_list_api(self):
        case_ref = self.case()
        case_id = case_ref.split("@")[0]
        task = self.task("--link", case_ref, "--candidate", "build-v1", title="下钻测试任务", kind="replay")
        ver = self.call("verify", "record", "--task", task["id"], "--case", case_ref,
                        data={"samples": {case_ref: SAMPLE}})
        idea = self.call("idea", "create", "--repo", "backend", "--title", "只读想法项",
                         data={"body": "## 思路\n- 极简列表"})
        issue = self.call("issue", "record", "--repo", "backend", "--title", "只读问题项",
                          "--fingerprint", "ui-test-fp-1", data={"body": "复现摘要"})

        # 1) /api/record 支持 verify / case / idea / issue（以及 case 带 version）
        for kind, uid in (
            ("verify", ver["id"]),
            ("case", case_id),
            ("idea", idea["id"]),
            ("issue", issue["id"]),
        ):
            st, _, body = self._http("GET", f"/api/record?work=demo&kind={kind}&id={uid}")
            self.assertEqual(st, 200, (kind, body))
            self.assertEqual(json.loads(body)["record"]["id"], uid)

        st_cv, _, body_cv = self._http("GET", f"/api/record?work=demo&kind=case&id={case_id}&version=1")
        self.assertEqual(st_cv, 200, body_cv)
        self.assertEqual(json.loads(body_cv)["record"]["version"], 1)

        # 2) 非法 kind / 前缀不匹配 / 非法 version -> 400
        for bad_rec in (
            "/api/record?work=demo&kind=feedback&id=FB-0123456789ab",
            "/api/record?work=demo&kind=secret&id=TASK-0123456789ab",
            f"/api/record?work=demo&kind=idea&id={task['id']}",
            f"/api/record?work=demo&kind=issue&id={idea['id']}",
            f"/api/record?work=demo&kind=case&id={case_id}&version=0",
            f"/api/record?work=demo&kind=idea&id={idea['id']}&version=1",
        ):
            st_b, _, _ = self._http("GET", bad_rec)
            self.assertEqual(st_b, 400, bad_rec)

        # 3) /api/records?kind=idea|issue 只读列表 + 非法 kind 拒绝
        st_li, _, body_li = self._http("GET", "/api/records?work=demo&kind=idea")
        self.assertEqual(st_li, 200, body_li)
        self.assertEqual([x["id"] for x in json.loads(body_li)["items"]], [idea["id"]])

        st_ls, _, body_ls = self._http("GET", "/api/records?work=demo&kind=issue")
        self.assertEqual(st_ls, 200, body_ls)
        self.assertEqual([x["id"] for x in json.loads(body_ls)["items"]], [issue["id"]])

        for bad_list in (
            "/api/records?work=demo&kind=task",
            "/api/records?work=demo&kind=feedback",
            "/api/records?work=../etc&kind=idea",
        ):
            st_bl, _, _ = self._http("GET", bad_list)
            self.assertEqual(st_bl, 400, bad_list)

    def _raw_http(self, method, path, *, raw_headers=(), body=b""):
        """发送原始 HTTP/1.1 请求以精确验证 Host 伪造、Transfer-Encoding 与重复/非 ASCII Content-Length。"""
        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in raw_headers:
            lines.append(f"{k}: {v}")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_req)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        raw_resp = b"".join(chunks).decode("utf-8", "replace")
        head, _, body_text = raw_resp.partition("\r\n\r\n")
        head_lines = head.split("\r\n")
        status = int(head_lines[0].split(" ", 2)[1])
        hdrs = {}
        for ln in head_lines[1:]:
            if ":" in ln:
                k, _, v = ln.partition(":")
                hdrs[k.strip().lower()] = v.strip()
        return status, hdrs, body_text

    def test_security_guards_csrf_origin_payload_limit_input_validation_and_remote_bind(self):
        # 1) 缺 token / 错 token -> 403 且带 Connection: close
        st1, hdr1, _ = self._http("POST", "/api/action/feedback", body={"work": "demo", "title": "no token"})
        self.assertEqual(st1, 403)
        self.assertEqual(hdr1.get("Connection", "").lower(), "close")
        st2, _, _ = self._http("POST", "/api/action/feedback", body={"work": "demo", "title": "bad token"},
                               headers={"X-WF-Token": "wrong-token"})
        self.assertEqual(st2, 403)

        # 2) DNS Rebinding 防护：伪造 Host 头（含 ? / #）在 GET /、/static/*、/api/overview、POST 均返回 403
        for m, p, hdrs, b in (
            ("GET", "/", [("Host", f"evil.example:{self.port}")], b""),
            ("GET", "/", [("Host", f"127.0.0.1:{self.port}?x=1")], b""),
            ("GET", "/", [("Host", f"127.0.0.1:{self.port}#frag")], b""),
            ("GET", "/static/app.css", [("Host", f"evil.example:{self.port}")], b""),
            ("GET", "/static/app.js", [("Host", f"evil.example:{self.port}")], b""),
            ("GET", "/api/overview?work=demo", [("Host", f"evil.example:{self.port}")], b""),
            ("POST", "/api/action/feedback", [
                ("Host", f"evil.example:{self.port}"),
                ("X-WF-Token", self.token),
                ("Content-Type", "application/json"),
                ("Content-Length", "2"),
            ], b"{}"),
        ):
            st_h, _, _ = self._raw_http(m, p, raw_headers=hdrs, body=b)
            self.assertEqual(st_h, 403, (m, p, hdrs))
        self.assertEqual(
            wf_ui._http_status_for_wf({"ok": False, "error": {"code": "INVALID_OUTPUT"}}),
            502,
        )

        # 3) 恶意 Origin 与畸形 Origin 端口（:99999 / :abc / :0 / userinfo）均返回 403 且不崩溃
        for bad_origin in (
            "https://evil.example",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:abc",
            "http://127.0.0.1:0",
            f"http://attacker@127.0.0.1:{self.port}",
        ):
            st3, _, _ = self._http(
                "POST", "/api/action/feedback",
                body={"work": "demo", "title": "evil origin"},
                headers={"X-WF-Token": self.token, "Origin": bad_origin},
            )
            self.assertEqual(st3, 403, bad_origin)

        # 仅允许 loopback Origin 与监听地址
        self.assertTrue(wf_ui._origin_allowed("http://127.0.0.1:8765", 8765))
        self.assertTrue(wf_ui._origin_allowed("http://localhost:8765", 8765))
        self.assertFalse(wf_ui._origin_allowed("http://mybox.lan:8765", 8765))
        self.assertFalse(wf_ui._origin_allowed("http://127.0.0.1:9999", 8765))

        # 4) Transfer-Encoding: chunked、重复 Content-Length 与非 ASCII 数字 Content-Length（²）均拒绝并关连接
        base_post_hdrs = [
            ("Host", f"127.0.0.1:{self.port}"),
            ("X-WF-Token", self.token),
            ("Content-Type", "application/json"),
        ]
        st_te, hdr_te, _ = self._raw_http(
            "POST", "/api/action/feedback",
            raw_headers=[*base_post_hdrs, ("Transfer-Encoding", "chunked")],
            body=b"2\r\n{}\r\n0\r\n\r\n",
        )
        self.assertEqual(st_te, 501)
        self.assertEqual(hdr_te.get("connection"), "close")

        st_dup, hdr_dup, _ = self._raw_http(
            "POST", "/api/action/feedback",
            raw_headers=[*base_post_hdrs, ("Content-Length", "2"), ("Content-Length", "2")],
            body=b"{}",
        )
        self.assertEqual(st_dup, 400)
        self.assertEqual(hdr_dup.get("connection"), "close")

        st_uni, hdr_uni, _ = self._raw_http(
            "POST", "/api/action/feedback",
            raw_headers=[*base_post_hdrs, ("Content-Length", "\u00b2")],
            body=b"{}",
        )
        self.assertEqual(st_uni, 400)
        self.assertEqual(hdr_uni.get("connection"), "close")

        # 5) 非 JSON Content-Type -> 415
        st4, _, _ = self._http(
            "POST", "/api/action/feedback",
            body="plain text",
            headers={"X-WF-Token": self.token, "Content-Type": "text/plain"},
        )
        self.assertEqual(st4, 415)

        # 6) 超大请求体 (>64KB) -> 413
        huge_body = json.dumps({"work": "demo", "title": "big", "body": "x" * 70000}).encode("utf-8")
        st5, _, _ = self._http(
            "POST", "/api/action/feedback",
            body=huge_body,
            headers={"X-WF-Token": self.token, "Content-Type": "application/json"},
        )
        self.assertEqual(st5, 413)

        # 7) 路径穿越 / 非法 ID / 非法 link / 非法 status / 布尔 rev -> 400
        for bad_get in (
            "/api/overview?work=../etc",
            "/api/record?work=demo&kind=task&id=../../etc/passwd",
            "/api/record?work=demo&kind=secret&id=SEC-0123456789ab",
            "/api/feedback?work=../etc",
            "/api/feedback?work=demo&link=../../etc/passwd",
            "/api/feedback?work=demo&link=BAD-123",
            "/api/feedback?work=demo&status=invalid",
        ):
            st, _, _ = self._http("GET", bad_get)
            self.assertEqual(st, 400, bad_get)
        st_bool_rev, _, _ = self._http(
            "POST", "/api/action/plan-confirm",
            body={"work": "demo", "id": "PLAN-0123456789ab", "rev": True},
            headers={"X-WF-Token": self.token},
        )
        self.assertEqual(st_bool_rev, 400)

        # 8) 尝试绑定非 loopback（0.0.0.0）或传已砍掉的 --allow-remote -> 一律拒绝启动（退出码 2）
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/wf_ui.py"),
             "--repo-root", str(self.root), "--host", "0.0.0.0", "--port", "0", "--no-open"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stderr)["ok"])

        proc_rem = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/wf_ui.py"),
             "--repo-root", str(self.root), "--allow-remote", "--host", "0.0.0.0", "--port", "0", "--no-open"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc_rem.returncode, 2)

        # 9) 直接构造 CockpitServer 传入 0.0.0.0 / :: 必须拒绝；传入 localhost 规范化为 127.0.0.1
        for bad_host in ("0.0.0.0", "::", "192.168.1.10"):
            with self.assertRaises(ValueError, msg=bad_host):
                wf_ui.CockpitServer((bad_host, 0), repo_root=self.root)
        srv_local = wf_ui.CockpitServer(("localhost", 0), repo_root=self.root)
        try:
            self.assertEqual(srv_local.bound_host, "127.0.0.1")
            self.assertEqual(srv_local.server_address[0], "127.0.0.1")
        finally:
            srv_local.server_close()

    def test_local_write_actions_feedback_archive_and_removed_unlink_dep_via_http(self):
        auth_headers = {"X-WF-Token": self.token, "Origin": self.base_url}

        # 1) POST /api/action/feedback（含 - 开头标题防参数注入）
        st_fb, _, body_fb = self._http(
            "POST", "/api/action/feedback",
            body={"work": "demo", "title": "-cockpit feedback note", "body": "来自驾驶舱的真实反馈"},
            headers=auth_headers,
        )
        self.assertEqual(st_fb, 200, body_fb)
        fb_env = json.loads(body_fb)
        self.assertTrue(fb_env["ok"])
        fb_id = fb_env["result"]["id"]
        fb_doc = self.call("feedback", "show", fb_id)
        self.assertEqual(fb_doc["title"], "-cockpit feedback note")
        self.assertEqual(fb_doc["body"], "来自驾驶舱的真实反馈")

        # 1b) POST /api/action/feedback-archive：字段白名单与真实归档 + status=open|all 筛选
        for bad_arch in (
            {"work": "demo", "id": "TASK-0123456789ab"},
            {"work": "demo", "id": fb_id, "extra": "x"},
        ):
            st_ba, _, _ = self._http("POST", "/api/action/feedback-archive", body=bad_arch, headers=auth_headers)
            self.assertEqual(st_ba, 400, bad_arch)

        st_arch, _, body_arch = self._http(
            "POST", "/api/action/feedback-archive",
            body={"work": "demo", "id": fb_id},
            headers=auth_headers,
        )
        self.assertEqual(st_arch, 200, body_arch)
        self.assertEqual(json.loads(body_arch)["result"]["status"], "archived")

        # 默认 status=open 不再返回已归档批注；status=all 返回含 archived 的完整记录
        st_open, _, body_open = self._http("GET", "/api/feedback?work=demo")
        self.assertEqual(st_open, 200)
        self.assertEqual(json.loads(body_open)["items"], [])
        st_all, _, body_all = self._http("GET", "/api/feedback?work=demo&status=all")
        self.assertEqual(st_all, 200)
        all_items = json.loads(body_all)["items"]
        self.assertEqual([x["id"] for x in all_items], [fb_id])
        self.assertEqual(all_items[0]["status"], "archived")

        # 2) POST /api/action/plan-confirm：将 draft Plan 翻成 confirmed
        draft_p = self.call("plan", "create", "--repo", "backend", "--title", "UI 一键确认测试方案",
                            data={"body": "## 内容\n- 确认生效"})
        st_pc, _, body_pc = self._http(
            "POST", "/api/action/plan-confirm",
            body={"work": "demo", "id": draft_p["id"], "rev": draft_p["rev"]},
            headers=auth_headers,
        )
        self.assertEqual(st_pc, 200, body_pc)
        self.assertTrue(json.loads(body_pc)["ok"])
        self.assertEqual(self.call("plan", "show", draft_p["id"])["status"], "confirmed")

        # 3) 已移除的 POST /api/action/unlink-dep 返回 404（解绑依赖保留在 CLI）
        st_ul, _, _ = self._http(
            "POST", "/api/action/unlink-dep",
            body={"work": "demo", "id": "TASK-0123456789ab", "rev": 1, "dep_id": "TASK-abcdef012345"},
            headers=auth_headers,
        )
        self.assertEqual(st_ul, 404)

    def test_selection_annotation_feedback_api_agent_context_sync_and_review_isolation(self):
        auth_headers = {"X-WF-Token": self.token, "Origin": self.base_url}
        plan = self.call("plan", "create", "--repo", "backend", "--title", "带批注同步的方案",
                         data={"body": "## 架构\n- 保持零外部依赖"})
        self.call("plan", "confirm", plan["id"], "--rev", str(plan["rev"]))
        task = self._new_review_task("关联该方案的任务", links=[plan["id"]])

        ctx_clean = self.call("context", "--task", task["id"])
        self.assertNotIn("open_feedback", ctx_clean)
        plan_clean = self.call("plan", "show", plan["id"])
        self.assertNotIn("open_feedback", plan_clean)

        secret_quote = "SECRET-ANNOTATION-QUOTE-991"
        st_p, _, body_p = self._http(
            "POST", "/api/action/feedback",
            body={
                "work": "demo",
                "title": "方案选区批注",
                "link": plan["id"],
                "body": f"> {secret_quote}\n\n请把此处收敛为单函数实现",
            },
            headers=auth_headers,
        )
        self.assertEqual(st_p, 200, body_p)
        fb_plan_id = json.loads(body_p)["result"]["id"]

        st_t, _, body_t = self._http(
            "POST", "/api/action/feedback",
            body={
                "work": "demo",
                "title": "任务选区批注",
                "link": task["id"],
                "body": "> 任务验收补充\n\n增加边界单测",
            },
            headers=auth_headers,
        )
        self.assertEqual(st_t, 200, body_t)
        fb_task_id = json.loads(body_t)["result"]["id"]

        st_all, _, body_all = self._http("GET", "/api/feedback?work=demo")
        self.assertEqual(st_all, 200)
        fb_all = json.loads(body_all)
        self.assertEqual(fb_all["open_count"], 2)
        self.assertEqual({x["id"] for x in fb_all["items"]}, {fb_plan_id, fb_task_id})

        st_lnk, _, body_lnk = self._http("GET", f"/api/feedback?work=demo&link={plan['id']}")
        self.assertEqual(st_lnk, 200)
        fb_lnk = json.loads(body_lnk)
        self.assertEqual([x["id"] for x in fb_lnk["items"]], [fb_plan_id])
        self.assertIn(f"> {secret_quote}", fb_lnk["items"][0]["body"])
        self.assertEqual(fb_lnk["items"][0]["links"], [plan["id"]])

        _, _, ov_s = self._http("GET", "/api/overview?work=demo")
        self.assertEqual(json.loads(ov_s)["open_feedback_count"], 2)

        ctx_synced = self.call("context", "--task", task["id"])
        self.assertEqual({x["id"] for x in ctx_synced["open_feedback"]}, {fb_plan_id, fb_task_id})
        plan_synced = self.call("plan", "show", plan["id"])
        self.assertEqual([x["id"] for x in plan_synced["open_feedback"]], [fb_plan_id])
        fb_entry = plan_synced["open_feedback"][0]
        self.assertEqual(set(fb_entry.keys()), {"id", "title", "excerpt", "updated"})
        self.assertNotIn("body", fb_entry)
        self.assertIn(secret_quote, fb_entry["excerpt"])
        self.assertLessEqual(len(fb_entry["excerpt"]), 120)

        long_fb_ids = []
        for i in range(11):
            res_l = self.call("feedback", "record", "--title", f"长批注 {i}", "--link", plan["id"],
                              data={"body": f"长正文段落 {i} " + ("细节说明" * 60)})
            long_fb_ids.append(res_l["id"])
        plan_capped = self.call("plan", "show", plan["id"])
        self.assertEqual(len(plan_capped["open_feedback"]), 10)
        for item in plan_capped["open_feedback"]:
            self.assertEqual(set(item.keys()), {"id", "title", "excerpt", "updated"})
            self.assertLessEqual(len(item["excerpt"]), 120)
        for lfid in long_fb_ids:
            self.call("feedback", "archive", lfid, "--rev", "1", "--reason", "清理压测批注")

        # 盲审物理隔离铁律：CLI --view review 与 MCP review profile 均 0 泄漏
        ctx_rev = self.call("context", "--task", task["id"], "--view", "review")
        self.assertNotIn("open_feedback", ctx_rev)
        self.assertNotIn(secret_quote, json.dumps(ctx_rev, ensure_ascii=False))

        plan_rev = self.call("plan", "show", plan["id"], "--view", "review")
        self.assertNotIn("open_feedback", plan_rev)
        self.assertNotIn(secret_quote, json.dumps(plan_rev, ensure_ascii=False))

        rev_svc = mcp_tools.HomeWorkflowService(root=self.root, profile="review", default_work="demo")
        mcp_ctx_rev = rev_svc.dispatch("workhub_context", {"task": task["id"], "view": "review"})
        self.assertTrue(mcp_ctx_rev["ok"])
        self.assertNotIn("open_feedback", json.dumps(mcp_ctx_rev, ensure_ascii=False))
        self.assertNotIn(secret_quote, json.dumps(mcp_ctx_rev, ensure_ascii=False))
        mcp_plan_rev = rev_svc.dispatch("workhub_read", {"target": "record", "kind": "plan", "ids": [plan["id"]], "view": "review"})
        self.assertTrue(mcp_plan_rev["ok"])
        self.assertNotIn("open_feedback", json.dumps(mcp_plan_rev, ensure_ascii=False))
        self.assertNotIn(secret_quote, json.dumps(mcp_plan_rev, ensure_ascii=False))

        self.call("feedback", "archive", fb_plan_id, "--rev", "1", "--reason", "已按批注收敛")
        self.assertNotIn("open_feedback", self.call("plan", "show", plan["id"]))
        self.assertEqual([x["id"] for x in self.call("context", "--task", task["id"])["open_feedback"]], [fb_task_id])

    def test_review_view_case_suite_no_referenced_by_and_legacy_task_fields_stripped(self):
        case_ref = self.case()
        case_id = case_ref.split("@")[0]
        self.call("case", "suite", "smoke", "--case", case_ref)
        secret_case_fb = "SECRET-CASE-FB-LEAK-777"
        self.call("feedback", "record", "--title", secret_case_fb, "--link", case_ref)
        self.call("task", "create", "--repo", "backend", "--type", "review",
                  "--title", "SECRET-SUITE-TASK-888", "--acceptance", "套件验收", "--suite", "smoke@1")

        case_def = self.call("case", "show", case_id, "--version", "1")
        self.assertIn("referenced_by", case_def)
        self.assertIn(secret_case_fb, json.dumps(case_def, ensure_ascii=False))
        case_rev = self.call("case", "show", case_id, "--version", "1", "--view", "review")
        self.assertEqual(case_rev["view"], "review")
        self.assertNotIn("referenced_by", case_rev)
        self.assertNotIn(secret_case_fb, json.dumps(case_rev, ensure_ascii=False))

        suite_def = self.call("suite", "show", "smoke", "--version", "1")
        self.assertIn("SECRET-SUITE-TASK-888", json.dumps(suite_def["referenced_by"], ensure_ascii=False))
        suite_rev = self.call("suite", "show", "smoke", "--version", "1", "--view", "review", "--expand")
        self.assertEqual(suite_rev["view"], "review")
        self.assertNotIn("referenced_by", suite_rev)
        self.assertNotIn("SECRET-SUITE-TASK-888", json.dumps(suite_rev, ensure_ascii=False))
        self.assertNotIn("links", suite_rev["expanded_cases"][0])

        self.invoke("case", "show", case_id, "--view", "review", code=2, error="INVALID_INPUT")

        rev_svc = mcp_tools.HomeWorkflowService(root=self.root, profile="review", default_work="demo")
        mcp_case = rev_svc.dispatch("workhub_read", {"target": "record", "kind": "case", "ids": [case_id], "version": 1})
        self.assertTrue(mcp_case["ok"], mcp_case)
        self.assertNotIn("referenced_by", mcp_case["result"])
        self.assertNotIn(secret_case_fb, json.dumps(mcp_case, ensure_ascii=False))

        mcp_suite = rev_svc.dispatch("workhub_read", {"target": "record", "kind": "suite", "ids": ["smoke"], "version": 1})
        self.assertTrue(mcp_suite["ok"], mcp_suite)
        self.assertNotIn("referenced_by", mcp_suite["result"])
        self.assertNotIn("SECRET-SUITE-TASK-888", json.dumps(mcp_suite, ensure_ascii=False))

        t = self._new_review_task("含历史验收字段的任务")
        t_path = self.home / "tasks" / f"{t['id']}.md"
        head, sep, body = t_path.read_text(encoding="utf-8").partition("\n---\n")
        meta = json.loads(head[4:])
        meta["acceptance_digest"] = "sha256:" + ("a" * 64)
        meta["acceptance_ref"] = f"acceptance/{t['id']}.json"
        meta["code_review"] = {"acceptance_digest": "keep-review-scope-digest"}
        t_path.write_text("---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True) + sep + body, encoding="utf-8")

        shown = self.call("task", "show", t["id"])
        self.assertNotIn("acceptance_digest", shown)
        self.assertNotIn("acceptance_ref", shown)
        self.assertEqual(shown["code_review"]["acceptance_digest"], "keep-review-scope-digest")

        ctx = self.call("context", "--task", t["id"])
        self.assertNotIn("acceptance_digest", ctx["task"])
        self.assertNotIn("acceptance_ref", ctx["task"])
        self.assertEqual(ctx["task"]["code_review"]["acceptance_digest"], "keep-review-scope-digest")

    def test_top_level_wf_ui_help_route(self):
        proc = subprocess.run([sys.executable, "-B", str(ROOT / "wf"), "ui", "--help"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("--allow-remote", proc.stdout)
        self.assertIn("--port", proc.stdout)
        self.assertIn("loopback", proc.stdout)
        self.assertIn("WorkHub Cockpit", proc.stdout)

        proc2 = subprocess.run([sys.executable, "-B", str(ROOT / "wf"), "--work", "homerepo", "ui", "--help"],
                               capture_output=True, text=True)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertNotIn("--allow-remote", proc2.stdout)

        proc3 = subprocess.run([sys.executable, "-B", str(ROOT / "wf"), "--work=homerepo", "ui", "--help"],
                               capture_output=True, text=True)
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertNotIn("--allow-remote", proc3.stdout)


if __name__ == "__main__":
    unittest.main()
