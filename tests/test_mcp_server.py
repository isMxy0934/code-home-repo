"""验证本地零依赖 stdio MCP 服务（./wf-mcp）：协议规范、必填校验、透明隔离、盲审 profile 与 media 端到端闭环。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from _fast_cli import run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow.mcp_jobs import GateJobManager  # noqa: E402
from workflow.mcp_tools import build_server  # noqa: E402


class LocalMcpServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "home"
        self.root.mkdir()
        for item in ("AGENTS.md", "README.md", ".gitignore", "wf", "wf-mcp", ".agents", "docs", "examples", "packs", "scripts", "site"):
            src = ROOT / item
            if src.is_dir():
                shutil.copytree(src, self.root / item, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            elif src.exists():
                shutil.copy2(src, self.root / item)
        (self.root / "wf-mcp").chmod(0o755)
        self.media_dir = self.base / "studio-files"
        self.media_dir.mkdir()
        self.unregistered_dir = self.base / "random-project"
        self.unregistered_dir.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        self.env["GIT_CONFIG_GLOBAL"] = "/dev/null"

        # 若存在 packs/media，初始化两个 media Work（studio/solo）与示例质检用例
        self.case_id = None
        if (ROOT / "packs/media/workflow.json").is_file():
            self._wf("init", "studio", "--pack", "media", "--dir-path", f"drafts={self.media_dir}")
            self._wf("init", "solo", "--pack", "media", "--no-repo")

            # 为 studio 增加一个私有风格技能及参考文档，用于验证 work scope 与附带文件读取
            style_dir = self.root / "work/studio/skills/style-editorial"
            (style_dir / "references").mkdir(parents=True)
            (style_dir / "SKILL.md").write_text(
                "---\nname: style-editorial\ndescription: 克制杂志编辑部风\n---\n\n# 风格指南\n短句优先。\n",
                encoding="utf-8",
            )
            (style_dir / "references/examples.md").write_text("# 范例\n真实场景切片。\n", encoding="utf-8")
            (style_dir / "helper.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

            # 创建一个发布版质检用例，供 media/content 闭环复用
            created_case = self._wf(
                "--work", "studio", "case", "create", "--title", "发稿前质检",
                "--input", "-",
                payload={"body": "检查无禁用词与图文一致", "rules": {"runner": "checklist-v1"}},
            )
            self.case_id = created_case["result"]["id"]
            self._wf("--work", "studio", "case", "publish", self.case_id, "--rev", "1")

    def _wf(self, *args, payload=None, code=0):
        raw_payload = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload
        p = run_wf(self.root, args, payload=raw_payload, cwd=self.root, env=self.env, timeout=20)
        self.assertEqual(p.returncode, code, (args, p.stdout[:1200], p.stderr))
        return json.loads(p.stdout)

    def _mcp_session(self, requests, *, extra_args=()):
        """通过真实子进程 stdio 驱动 ./wf-mcp，验证每行 stdout 均为合法 JSON-RPC 2.0 响应。"""
        cmd = [sys.executable, "-B", str(self.root / "wf-mcp"), *extra_args]
        lines = []
        for req in requests:
            lines.append(req if isinstance(req, str) else json.dumps(req, ensure_ascii=False))
        proc = subprocess.run(
            cmd,
            input=("\n".join(lines) + "\n").encode("utf-8"),
            capture_output=True,
            cwd=str(self.unregistered_dir),  # 刻意不在 home-repo 根目录启动
            env=self.env,
            timeout=30,
            shell=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        raw_lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        parsed = [json.loads(ln) for ln in raw_lines]
        for msg in parsed:
            self.assertEqual(msg.get("jsonrpc"), "2.0")
        return parsed

    @staticmethod
    def _tool_payload(rpc_reply):
        res = rpc_reply["result"]
        text_out = res["content"][0]["text"]
        return json.loads(text_out), res["isError"]

    def test_stdio_protocol_negotiation_notifications_and_errors(self):
        replies = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "unknown/method"},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
            "{broken json",
        ])
        # Notification 不应产生响应：总共应有 6 条响应
        self.assertEqual(len(replies), 6)
        self.assertEqual(replies[0]["id"], 1)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "workhub")
        self.assertIn("WorkHub", replies[0]["result"]["instructions"])
        self.assertEqual(replies[1]["id"], 2)
        self.assertEqual(replies[1]["result"], {})

        tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {
                "workhub_resolve",
                "workhub_init",
                "workhub_context",
                "workhub_read",
                "workhub_record_write",
                "workhub_task_action",
                "workhub_worktree",
                "workhub_gate",
            },
        )
        # 未配置 --default-work / --pack 时，初始化强制 work+pack 必填，写工具强制 work 必填
        self.assertEqual(tools["workhub_init"]["inputSchema"]["required"], ["work", "pack"])
        self.assertEqual(tools["workhub_record_write"]["inputSchema"]["required"], ["work", "kind", "action"])
        self.assertEqual(tools["workhub_task_action"]["inputSchema"]["required"], ["work", "action", "task_id"])
        self.assertEqual(tools["workhub_read"]["inputSchema"]["required"], ["target"])

        self.assertEqual(replies[3]["error"]["code"], -32601)
        self.assertEqual(replies[4]["error"]["code"], -32602)
        self.assertEqual(replies[5]["error"]["code"], -32700)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_default_work_relaxes_required_and_resolves_cwd(self):
        replies = self._mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "workhub_resolve",
                    "arguments": {"cwd": str(self.media_dir)},
                }},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "workhub_resolve",
                    "arguments": {"cwd": str(self.unregistered_dir)},
                }},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {},
                }},
            ],
            extra_args=("--default-work", "solo"),
        )
        tools = {t["name"]: t for t in replies[1]["result"]["tools"]}
        self.assertEqual(tools["workhub_record_write"]["inputSchema"]["required"], ["kind", "action"])
        self.assertEqual(tools["workhub_task_action"]["inputSchema"]["required"], ["action", "task_id"])

        matched, is_err = self._tool_payload(replies[2])
        self.assertFalse(is_err)
        self.assertEqual(matched["result"]["resolution"], "matched")
        self.assertEqual(matched["result"]["matched_works"], ["studio"])

        unreg, is_err = self._tool_payload(replies[3])
        self.assertFalse(is_err)
        self.assertEqual(unreg["result"]["resolution"], "not_registered")

        # 2025-06-18 附带 structuredContent，且不传 work 时命中 --default-work solo
        self.assertIn("structuredContent", replies[4]["result"])
        ctx, is_err = self._tool_payload(replies[4])
        self.assertFalse(is_err)
        self.assertEqual(ctx["work"], "solo")
        self.assertEqual(ctx["result"]["execution_mode"], "mcp")
        self.assertIn("core_rules", ctx["result"])
        self.assertIn("业务代码与创作产物", ctx["result"]["core_rules"])
        # 内部路径字段全部剥离，不暴露 Home Repo 内部文件位置
        for rkey in ("pack_rules", "work_rules"):
            self.assertNotIn("path", ctx["result"][rkey])
        for sk in ctx["result"]["skills"]:
            self.assertNotIn("path", sk)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_skill_read_security_and_companion_files(self):
        server = build_server(root=self.root, profile="default")

        def call(name, arguments):
            reply = server.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        # 读取 work 级私有风格技能与附带参考文档
        res, is_err = call("workhub_read", {
            "target": "skill",
            "work": "studio",
            "skill_name": "style-editorial",
        })
        self.assertFalse(is_err)
        self.assertEqual(res["result"]["scope"], "work")
        self.assertIn("短句优先", res["result"]["content"])
        self.assertEqual(res["result"]["companion_files"], ["references/examples.md"])

        ref, is_err = call("workhub_read", {
            "target": "skill",
            "work": "studio",
            "skill_name": "style-editorial",
            "file": "references/examples.md",
        })
        self.assertFalse(is_err)
        self.assertIn("真实场景切片", ref["result"]["content"])

        # 拦截脚本文件、路径穿越和软链接
        sh_res, is_err = call("workhub_read", {
            "target": "skill",
            "work": "studio",
            "skill_name": "style-editorial",
            "file": "helper.sh",
        })
        self.assertTrue(is_err)
        self.assertEqual(sh_res["error"]["code"], "FORBIDDEN")

        trav, is_err = call("workhub_read", {
            "target": "skill",
            "work": "studio",
            "skill_name": "style-editorial",
            "file": "../../../config/rules.md",
        })
        self.assertTrue(is_err)
        self.assertEqual(trav["error"]["code"], "UNSAFE_PATH")

        secret = self.base / "outside-secret.md"
        secret.write_text("SECRET", encoding="utf-8")
        link_path = self.root / "work/studio/skills/style-editorial/references/leak.md"
        link_path.symlink_to(secret)
        sym, is_err = call("workhub_read", {
            "target": "skill",
            "work": "studio",
            "skill_name": "style-editorial",
            "file": "references/leak.md",
        })
        self.assertTrue(is_err)
        self.assertEqual(sym["error"]["code"], "UNSAFE_PATH")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_media_end_to_end_closed_loop_and_review_profile_isolation(self):
        # 在一个真实 stdio 会话里，对 studio 跑完 media/content 完整闭环（含特殊字符正文、rev 冲突校验、签收与结案）
        tricky_body = (
            "## 大纲\n\n"
            "测试多行正文与特殊符号：`backticks`、$HOME、\"双引号\"、'单引号'。\n\n"
            "## 验收点\n\n"
            "成稿交付至 ready/ep01/article.md 并锁定 SHA-256。\n"
        )
        # Step 1: 建 Idea、建 Plan、确认 Plan、建 Task
        step1 = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": "studio",
                    "kind": "idea",
                    "action": "create",
                    "title": "AI 工具为什么越用越累",
                    "body": "切入角度：反效率焦虑。",
                },
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": "studio",
                    "kind": "plan",
                    "action": "create",
                    "title": "第 1 期大纲与定稿蓝图",
                    "body": tricky_body,
                    "key": "plan-ep01",
                },
            }},
        ])
        idea_res, err = self._tool_payload(step1[1])
        self.assertFalse(err, idea_res)
        plan_res, err = self._tool_payload(step1[2])
        self.assertFalse(err, plan_res)
        plan_id = plan_res["result"]["id"]
        self.assertIn("$HOME", plan_res["result"]["body"])
        self.assertIn("`backticks`", plan_res["result"]["body"])

        # Step 2: 确认 Plan + 创建关联任务（正文点名 style-editorial 供后续盲审动态放行）+ 验证未锁定产物前 check 的 MCP 化提示与跨类型批量读取
        idea_id = idea_res["result"]["id"]
        step2 = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": "studio",
                    "kind": "plan",
                    "action": "confirm",
                    "id": plan_id,
                    "rev": 1,
                },
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": "studio",
                    "kind": "task",
                    "action": "create",
                    "title": "公众号长文：AI 工具为什么越用越累",
                    "task_type": "content",
                    "links": [plan_id, f"{self.case_id}@1"],
                    "body": "目标风格：style-editorial\n按确认大纲完成正文、配图与打包。",
                },
            }},
        ])
        _, err = self._tool_payload(step2[1])
        self.assertFalse(err)
        task_res, err = self._tool_payload(step2[2])
        self.assertFalse(err, task_res)
        task_id = task_res["result"]["id"]

        # 验证 media 未锁定产物前 check 返回 MCP 化 pin_artifacts 提示（严禁出现 gate run），且跨类型 ids 一次批量读齐
        pre_check = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {"work": "studio", "action": "check", "task_id": task_id},
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "workhub_read",
                "arguments": {"work": "studio", "target": "record", "ids": [idea_id, plan_id, task_id]},
            }},
        ])
        chk0, err = self._tool_payload(pre_check[1])
        self.assertTrue(err)
        raw_chk0 = json.dumps(chk0, ensure_ascii=False)
        self.assertNotIn("gate run", raw_chk0)
        self.assertTrue(any(
            a.get("mcp_tool") == "workhub_task_action" and a.get("action") == "pin_artifacts"
            for a in chk0["result"]["next_actions"]
        ), chk0["result"]["next_actions"])

        mixed_read, err = self._tool_payload(pre_check[2])
        self.assertFalse(err, mixed_read)
        self.assertEqual([item["id"] for item in mixed_read["result"]["items"]], [idea_id, plan_id, task_id])

        # Step 2.5: 验证 --profile review 硬隔离（物理不可见写工具、禁止普通 context/search，但放行 media-review 与动态 style-editorial）
        rev_replies = self._mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {"work": "studio", "task": task_id, "view": "review"},
                }},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "workhub_read",
                    "arguments": {"work": "studio", "target": "skill", "skill_name": "style-editorial", "task": task_id},
                }},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "workhub_read",
                    "arguments": {"work": "studio", "target": "skill", "skill_name": "media-produce", "task": task_id},
                }},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                    "name": "workhub_read",
                    "arguments": {"work": "studio", "target": "search", "query": "AI"},
                }},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                    "name": "workhub_record_write",
                    "arguments": {"work": "studio", "kind": "idea", "action": "create", "title": "blocked"},
                }},
                {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {
                    "name": "workhub_read",
                    "arguments": {"work": "studio", "target": "record", "ids": [plan_id, task_id]},
                }},
            ],
            extra_args=("--profile", "review"),
        )
        rev_tools = {t["name"] for t in rev_replies[1]["result"]["tools"]}
        self.assertEqual(rev_tools, {"workhub_context", "workhub_read"})
        rev_ctx, err = self._tool_payload(rev_replies[2])
        self.assertFalse(err, rev_ctx)
        self.assertEqual(rev_ctx["result"]["view"], "review")
        style_ok, err = self._tool_payload(rev_replies[3])
        self.assertFalse(err, style_ok)
        self.assertEqual(style_ok["result"]["name"], "style-editorial")
        prod_denied, err = self._tool_payload(rev_replies[4])
        self.assertTrue(err)
        self.assertEqual(prod_denied["error"]["code"], "FORBIDDEN")
        search_denied, err = self._tool_payload(rev_replies[5])
        self.assertTrue(err)
        self.assertEqual(search_denied["error"]["code"], "FORBIDDEN")
        # 未注册写工具在协议层直接拦截
        self.assertEqual(rev_replies[6]["error"]["code"], -32602)
        # 盲审模式下跨类型混入 TASK- 必须物理拦截
        mixed_denied, err = self._tool_payload(rev_replies[7])
        self.assertTrue(err)
        self.assertEqual(mixed_denied["error"]["code"], "FORBIDDEN")

        # Step 3: 产出成品包、推进至 producing -> reviewing 并锁定 SHA-256、登记质检、人工签收、结案
        ready_dir = self.media_dir / "ready/ep01"
        ready_dir.mkdir(parents=True)
        (ready_dir / "article.md").write_text("# AI 工具为什么越用越累\n\n正文内容。\n", encoding="utf-8")

        step3 = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {"work": "studio", "action": "advance", "task_id": task_id, "rev": 1, "stage": "producing"},
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {
                    "work": "studio",
                    "action": "advance",
                    "task_id": task_id,
                    "rev": 2,
                    "stage": "reviewing",
                    "artifacts": ["drafts:ready/ep01/article.md"],
                },
            }},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": "studio",
                    "kind": "verify",
                    "action": "record",
                    "id": task_id,
                    "cases": [f"{self.case_id}@1"],
                    "samples": {f"{self.case_id}@1": {"status": "pass"}},
                    "summary": "smoke",
                },
            }},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {"work": "studio", "action": "check", "task_id": task_id},
            }},
        ])
        for idx in (1, 2, 3):
            payload, err = self._tool_payload(step3[idx])
            self.assertFalse(err, (idx, payload))
        # check 此时缺人工签收（ok=False, INCOMPLETE），但返回 review_digest
        chk, is_err = self._tool_payload(step3[4])
        self.assertTrue(is_err)
        self.assertEqual(chk["error"]["code"], "INCOMPLETE")
        digest = chk["result"]["review_digest"]
        self.assertTrue(digest)

        # 验证过期 rev 冲突拦截，然后用最新 rev 签收 + 结案（signoff 保持当前 rev 不变，从返回值读取 rev）
        step4 = self._mcp_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {"work": "studio", "action": "signoff", "task_id": task_id, "rev": 1, "digest": digest},
            }},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {"work": "studio", "action": "signoff", "task_id": task_id, "rev": 3, "digest": digest},
            }},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "workhub_task_action",
                "arguments": {
                    "work": "studio",
                    "action": "complete",
                    "task_id": task_id,
                    "rev": 3,
                    "conclusion": "MCP media 闭环验证完成。",
                },
            }},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "workhub_read",
                "arguments": {"work": "studio", "target": "record", "kind": "plan", "ids": [plan_id], "outline": True},
            }},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                "name": "workhub_read",
                "arguments": {"work": "studio", "target": "search", "query": "反效率焦虑"},
            }},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                "name": "workhub_read",
                "arguments": {"work": "studio", "target": "dashboard"},
            }},
        ])
        conflict, err = self._tool_payload(step4[1])
        self.assertTrue(err)
        self.assertEqual(conflict["error"]["code"], "CONFLICT")
        signed, err = self._tool_payload(step4[2])
        self.assertFalse(err, signed)
        done, err = self._tool_payload(step4[3])
        self.assertFalse(err, done)
        self.assertEqual(done["result"]["status"], "done")
        outline, err = self._tool_payload(step4[4])
        self.assertFalse(err, outline)
        self.assertIn("headings", outline["result"])
        searched, err = self._tool_payload(step4[5])
        self.assertFalse(err, searched)
        self.assertGreaterEqual(len(searched["result"]["items"]), 1)
        dash, err = self._tool_payload(step4[6])
        self.assertFalse(err, dash)
        self.assertEqual(dash["result"]["task"]["count"], 0)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_pack_filter_and_zero_cli_work_init(self):
        # 额外建一个 coding Work，验证 --pack media 物理过滤掉 coding Work，同时支持 --default-work 指向现有 studio
        self._wf("init", "acme", "--pack", "coding", "--no-repo")
        new_blog_dir = self.base / "new-blog-files"
        new_blog_dir.mkdir()
        replies = self._mcp_session(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "workhub_resolve",
                    "arguments": {},
                }},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {"work": "acme"},
                }},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {},
                }},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                    "name": "workhub_init",
                    "arguments": {"work": "missing-dir-blog"},
                }},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                    "name": "workhub_init",
                    "arguments": {"work": "new-blog", "workspace_dir": str(new_blog_dir), "dry_run": True},
                }},
                {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {
                    "name": "workhub_init",
                    "arguments": {"work": "new-blog", "workspace_dir": str(new_blog_dir)},
                }},
                {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {"work": "new-blog"},
                }},
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {
                    "name": "workhub_context",
                    "arguments": {"work": "solo"},
                }},
            ],
            extra_args=("--pack", "media", "--default-work", "studio"),
        )
        tools = {t["name"]: t for t in replies[1]["result"]["tools"]}
        # --pack media 自动隐藏 coding 专属工具（worktree/gate）与 coding 专属字段，保持 6 个精简工具
        self.assertEqual(
            set(tools),
            {
                "workhub_resolve",
                "workhub_init",
                "workhub_context",
                "workhub_read",
                "workhub_record_write",
                "workhub_task_action",
            },
        )
        self.assertNotIn("prs", tools["workhub_task_action"]["inputSchema"]["properties"])
        self.assertNotIn("deployed_at", tools["workhub_task_action"]["inputSchema"]["properties"])
        self.assertIn("artifacts", tools["workhub_task_action"]["inputSchema"]["properties"])
        self.assertEqual(tools["workhub_init"]["inputSchema"]["required"], ["work"])
        self.assertEqual(tools["workhub_init"]["inputSchema"]["properties"]["pack"]["enum"], ["media"])

        resolved, err = self._tool_payload(replies[2])
        self.assertFalse(err, resolved)
        work_names = [w["name"] for w in resolved["result"]["works"]]
        self.assertIn("studio", work_names)
        self.assertNotIn("acme", work_names)
        self.assertEqual([p["name"] for p in resolved["result"]["available_packs"]], ["media"])
        self.assertEqual(resolved["result"]["default_work"], "studio")

        denied, err = self._tool_payload(replies[3])
        self.assertTrue(err)
        self.assertEqual(denied["error"]["code"], "FORBIDDEN")

        default_ctx, err = self._tool_payload(replies[4])
        self.assertFalse(err, default_ctx)
        self.assertEqual(default_ctx["work"], "studio")
        self.assertEqual(default_ctx["result"]["pack"], "media")
        self.assertEqual(default_ctx["result"]["output_dirs"][0]["path"], str(self.media_dir))
        self.assertEqual(default_ctx["result"]["output_dirs"][0]["source"], "resource")

        # 新建 media Work 未指定落盘位置时应报错拦截
        missing_dir, err = self._tool_payload(replies[5])
        self.assertTrue(err)
        self.assertEqual(missing_dir["error"]["code"], "INVALID_INPUT")

        dry, err = self._tool_payload(replies[6])
        self.assertFalse(err, dry)
        self.assertTrue(dry["dry_run"])

        created, err = self._tool_payload(replies[7])
        self.assertFalse(err, created)
        self.assertEqual(created["work"], "new-blog")

        new_ctx, err = self._tool_payload(replies[8])
        self.assertFalse(err, new_ctx)
        self.assertEqual(new_ctx["work"], "new-blog")
        self.assertEqual(new_ctx["result"]["pack"], "media")
        self.assertEqual(new_ctx["result"]["output_dirs"][0]["alias"], "workspace")
        self.assertEqual(new_ctx["result"]["output_dirs"][0]["path"], str(new_blog_dir))

        # 旧的无外置目录 media Work（solo）应明确透出当前 work/<name> 目录作为回退落盘位置
        solo_ctx, err = self._tool_payload(replies[9])
        self.assertFalse(err, solo_ctx)
        self.assertEqual(solo_ctx["result"]["output_dirs"][0]["source"], "work_internal")
        self.assertEqual(solo_ctx["result"]["output_dirs"][0]["path"], str((self.root / "work/solo").resolve()))

        # 验证脱敏调用审计日志已落盘 .local/mcp/events.jsonl 且不含正文泄露
        log_file = self.root / ".local/mcp/events.jsonl"
        self.assertTrue(log_file.is_file())
        log_lines = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertGreaterEqual(len(log_lines), 8)
        self.assertTrue(any(e["tool"] == "workhub_context" and e["error_code"] == "FORBIDDEN" for e in log_lines))
        self.assertTrue(any(e["tool"] == "workhub_init" and e["ok"] and e["work"] == "new-blog" for e in log_lines))
        for e in log_lines:
            self.assertIn("duration_ms", e)
            self.assertNotIn("body", e)

    def test_coding_pack_tools_worktree_async_gate_and_pruning(self):
        # 准备一个本地 Git 仓并用 --local-origin 初始化 coding Work，验证 8 工具全链路 + 异步 gate 作业
        repo_dir = self.base / "acme-api"
        repo_dir.mkdir()
        (repo_dir / "README.md").write_text("# acme-api\n", encoding="utf-8")
        wt_base = self.base / "wt-base"
        self._wf(
            "init", "acme", "--pack", "coding",
            "--repo-path", f"api={repo_dir}",
            "--worktree-dir", str(wt_base),
            "--local-origin",
        )
        server = build_server(root=self.root, profile="default", pack_filter="coding", default_work="acme")
        specs = {t["name"]: t for t in server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        self.assertEqual(len(specs), 8)
        self.assertIn("workhub_worktree", specs)
        self.assertIn("workhub_gate", specs)
        # --pack coding 自动裁剪 media 专属 artifacts 字段，保留 coding 专属字段
        self.assertNotIn("artifacts", specs["workhub_task_action"]["inputSchema"]["properties"])
        self.assertIn("prs", specs["workhub_task_action"]["inputSchema"]["properties"])
        self.assertIn("review_of", specs["workhub_task_action"]["inputSchema"]["properties"])

        def call(name, arguments):
            reply = server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        # 1. 验证 issue / case / suite / feedback / idea promote / task create
        iss, err = call("workhub_record_write", {
            "kind": "issue", "action": "record", "title": "搜索偶发超时",
            "repos": ["api"], "priority": "P2", "body": "压测发现慢查询。",
        })
        self.assertFalse(err, iss)
        iss_id = iss["result"]["id"]
        obs, err = call("workhub_record_write", {
            "kind": "issue", "action": "observe", "id": iss_id, "rev": 1, "note": "补充一次耗时样本",
        })
        self.assertFalse(err, obs)

        case_res, err = call("workhub_record_write", {
            "kind": "case", "action": "create", "title": "接口冒烟",
            "repos": ["api"], "body": "校验 /health 超时率",
            "rules": {"metric": "timeout", "min_samples": 100, "max_rate": 0.02, "snapshot": "v1"},
        })
        self.assertFalse(err, case_res)
        cid = case_res["result"]["id"]
        pub, err = call("workhub_record_write", {"kind": "case", "action": "publish", "id": cid, "rev": 1})
        self.assertFalse(err, pub)
        suite, err = call("workhub_record_write", {
            "kind": "case", "action": "suite", "suite_name": "core-smoke", "cases": [f"{cid}@1"],
        })
        self.assertFalse(err, suite)

        fb, err = call("workhub_record_write", {"kind": "feedback", "action": "record", "title": "门禁反馈"})
        self.assertFalse(err, fb)

        task_res, err = call("workhub_record_write", {
            "kind": "task", "action": "create", "title": "修复搜索超时",
            "repos": ["api"], "level": "light", "branch": "fix-timeout", "prs": ["101"],
        })
        self.assertFalse(err, task_res)
        tid = task_res["result"]["id"]

        # 2. 验证 summary / env / status / doctor / retro 只读入口
        summ, err = call("workhub_read", {"target": "summary", "task_id": tid, "format": "markdown"})
        self.assertFalse(err, summ)
        self.assertIn(tid, json.dumps(summ["result"], ensure_ascii=False))

        env_list, err = call("workhub_read", {"target": "env"})
        self.assertFalse(err, env_list)
        st, err = call("workhub_read", {"target": "status"})
        self.assertFalse(err, st)
        doc, err = call("workhub_read", {"target": "doctor", "local": True})
        self.assertFalse(err, doc)
        ret, err = call("workhub_read", {"target": "retro", "retro_action": "stats", "days": 7})
        self.assertFalse(err, ret)

        # 3. 验证 task check 的 coding 门禁缺口投影为 workhub_gate(action='start')
        chk, is_err = call("workhub_task_action", {"action": "check", "task_id": tid})
        self.assertTrue(is_err)
        self.assertTrue(any(
            a.get("mcp_tool") == "workhub_gate" and a.get("mcp_args", {}).get("action") == "start"
            for a in chk["result"]["next_actions"]
        ), chk["result"]["next_actions"])

        # 4. 验证 workhub_worktree add & list + 异步 workhub_gate start -> status -> succeeded
        wt_add, err = call("workhub_worktree", {"action": "add", "alias": "api", "target": "fix-timeout", "task_id": tid})
        self.assertFalse(err, wt_add)
        wt_list, err = call("workhub_worktree", {"action": "list"})
        self.assertFalse(err, wt_list)
        wt_path = wt_base / "acme-api" / "fix-timeout"
        self.assertTrue(wt_path.is_dir())
        # 在工作树里增加一个最小单测并提交，供 --local-origin 默认测试门禁（discover -s tests）跑出通过用例
        (wt_path / "tests").mkdir(exist_ok=True)
        (wt_path / "tests/test_smoke.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        for git_cmd in (
            ["git", "-C", str(wt_path), "add", "tests/test_smoke.py"],
            ["git", "-C", str(wt_path), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "add smoke test"],
        ):
            r = subprocess.run(git_cmd, capture_output=True, text=True, env=self.env)
            self.assertEqual(r.returncode, 0, r.stderr)

        started, err = call("workhub_gate", {
            "action": "start", "alias": "api", "tree": str(wt_path), "task_id": tid,
        })
        self.assertFalse(err, started)
        job_id = started["result"]["job_id"]
        self.assertTrue(job_id.startswith("job-"))

        import time
        final_snap = None
        for _ in range(100):
            polled, err = call("workhub_gate", {"action": "status", "job_id": job_id})
            self.assertFalse(err, polled)
            if polled["result"]["status"] != "running":
                final_snap = polled["result"]
                break
            time.sleep(0.1)
        self.assertIsNotNone(final_snap, "异步门禁作业未在预期时间内结束")
        self.assertEqual(final_snap["status"], "succeeded", final_snap)
        self.assertTrue(final_snap["envelope"]["ok"])
        self.assertTrue(final_snap["envelope"]["result"]["verify"].startswith("VER-"))

        # 5. 验证 complete + deliver 事后补录
        comp, err = call("workhub_task_action", {
            "action": "complete", "task_id": tid, "rev": final_snap["envelope"]["result"]["task"]["rev"],
            "prs": ["101"], "conclusion": "已通过门禁。",
        })
        self.assertFalse(err, comp)
        deliv, err = call("workhub_task_action", {
            "action": "deliver", "task_id": tid, "rev": comp["result"]["rev"],
            "note": "已合入并完成上线观察。",
        })
        self.assertFalse(err, deliv)

    def test_async_gate_job_cancel_terminates_process_group(self):
        mgr = GateJobManager()
        snap = mgr.start(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=self.root,
            env=self.env,
            meta={"work": "acme", "alias": "api"},
        )
        self.assertEqual(snap["status"], "running")
        cancelled = mgr.cancel(snap["job_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        after = mgr.status(snap["job_id"])
        self.assertEqual(after["status"], "cancelled")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_task_dag_passthrough_views_and_review_profile_isolation(self):
        server = build_server(root=self.root, profile="default")
        review_server = build_server(root=self.root, profile="review")

        def call(srv, name, arguments):
            reply = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        plan, err = call(server, "workhub_record_write", {
            "work": "studio", "kind": "plan", "action": "create",
            "title": "MCP DAG 测试方案", "body": "## 大纲\n- 节 1",
        })
        self.assertFalse(err, plan)
        pid = plan["result"]["id"]
        _, err = call(server, "workhub_record_write", {
            "work": "studio", "kind": "plan", "action": "confirm", "id": pid, "rev": 1,
        })
        self.assertFalse(err)

        t1, err = call(server, "workhub_record_write", {
            "work": "studio", "kind": "task", "action": "create",
            "title": "上游图文初稿", "links": [pid],
        })
        self.assertFalse(err, t1)
        t1_id = t1["result"]["id"]

        t2, err = call(server, "workhub_record_write", {
            "work": "studio", "kind": "task", "action": "create",
            "title": "下游多平台分发", "links": [pid], "depends_on": [t1_id],
        })
        self.assertFalse(err, t2)
        t2_id = t2["result"]["id"]
        self.assertEqual(t2["result"]["depends_on"], [t1_id])

        # dashboard.dag 与 plan show.dag_summary 通过 workhub_read 原样暴露
        dash, err = call(server, "workhub_read", {"work": "studio", "target": "dashboard"})
        self.assertFalse(err, dash)
        self.assertIn("dag", dash["result"])
        self.assertEqual([x["id"] for x in dash["result"]["dag"]["ready_tasks"]], [t1_id])
        self.assertEqual([x["id"] for x in dash["result"]["dag"]["blocked_tasks"]], [t2_id])
        self.assertFalse(dash["result"]["dag"]["escalation_needed"])

        plan_rec, err = call(server, "workhub_read", {"work": "studio", "target": "record", "ids": [pid]})
        self.assertFalse(err, plan_rec)
        self.assertEqual(plan_rec["result"]["dag_summary"]["ready"], [t1_id])
        self.assertEqual(plan_rec["result"]["dag_summary"]["blocked"], [t2_id])

        # workhub_read(target='search', ready=True) 仅返回可领单活跃任务，非 task 拒绝，review profile 拒绝
        ready_res, err = call(server, "workhub_read", {"work": "studio", "target": "search", "ready": True})
        self.assertFalse(err, ready_res)
        self.assertEqual([x["id"] for x in ready_res["result"]["items"]], [t1_id])
        bad_ready, is_err = call(server, "workhub_read", {
            "work": "studio", "target": "search", "kind": "plan", "ready": True,
        })
        self.assertTrue(is_err)
        self.assertEqual(bad_ready["error"]["code"], "INVALID_INPUT")
        rev_ready, is_err = call(review_server, "workhub_read", {
            "work": "studio", "target": "search", "ready": True,
        })
        self.assertTrue(is_err)
        self.assertEqual(rev_ready["error"]["code"], "FORBIDDEN")

        # task check 投影依赖缺口：diagnostics 与 next_actions 均携带真实上游 ID（非占位符）
        chk, is_err = call(server, "workhub_task_action", {"work": "studio", "action": "check", "task_id": t2_id})
        self.assertTrue(is_err)
        self.assertEqual(chk["result"]["depends_on"], [t1_id])
        self.assertTrue(any(
            d.get("code") == "upstream_pending" and d.get("mcp_args", {}).get("task_id") == t1_id
            for d in chk["result"]["diagnostics"]
        ), chk["result"]["diagnostics"])
        self.assertTrue(any(
            a.get("action") == "check_upstream_task" and a.get("mcp_args", {}).get("task_id") == t1_id
            for a in chk["result"]["next_actions"]
        ), chk["result"]["next_actions"])

        # 取消上游后，返回 impacted_dependents 与告警；next_actions 携带真实 remove_depends_on=[t1_id]
        cancelled, err = call(server, "workhub_task_action", {
            "work": "studio", "action": "cancel", "task_id": t1_id, "rev": 1, "reason": "取消初稿",
        })
        self.assertFalse(err, cancelled)
        self.assertEqual([x["id"] for x in cancelled["result"]["impacted_dependents"]], [t2_id])
        self.assertTrue(any(t2_id in w for w in cancelled["warnings"]))

        chk_c, is_err = call(server, "workhub_task_action", {"work": "studio", "action": "check", "task_id": t2_id})
        self.assertTrue(is_err)
        self.assertTrue(any(
            d.get("code") == "upstream_cancelled"
            and d.get("mcp_args", {}).get("remove_depends_on") == [t1_id]
            for d in chk_c["result"]["diagnostics"]
        ), chk_c["result"]["diagnostics"])
        self.assertTrue(any(
            a.get("action") == "unlink_cancelled_dependency"
            and a.get("mcp_args", {}).get("remove_depends_on") == [t1_id]
            for a in chk_c["result"]["next_actions"]
        ), chk_c["result"]["next_actions"])

        unlinked, err = call(server, "workhub_task_action", {
            "work": "studio", "action": "link", "task_id": t2_id, "rev": 1, "remove_depends_on": [t1_id],
        })
        self.assertFalse(err, unlinked)
        self.assertNotIn("depends_on", unlinked["result"])

        # closed-loop coding Work 下经 MCP 尝试解除正常上游依赖仍返回 FORBIDDEN
        repo_dir = self.base / "mcp-cl-repo"
        repo_dir.mkdir()
        wt_base = self.base / "mcp-cl-wts"
        wt_base.mkdir()
        self._wf(
            "init", "clwork", "--pack", "coding",
            "--repo-path", f"api={repo_dir}",
            "--worktree-dir", str(wt_base),
            "--local-origin", "--closed-loop", "auto-dev",
        )
        cl_t1, err = call(server, "workhub_record_write", {
            "work": "clwork", "kind": "task", "action": "create", "repos": ["api"], "title": "MCP 闭环上游",
        })
        self.assertFalse(err, cl_t1)
        cl_t2, err = call(server, "workhub_record_write", {
            "work": "clwork", "kind": "task", "action": "create", "repos": ["api"],
            "title": "MCP 闭环下游", "depends_on": [cl_t1["result"]["id"]],
        })
        self.assertFalse(err, cl_t2)
        forbid, is_err = call(server, "workhub_task_action", {
            "work": "clwork", "action": "link", "task_id": cl_t2["result"]["id"],
            "rev": 1, "remove_depends_on": [cl_t1["result"]["id"]],
        })
        self.assertTrue(is_err)
        self.assertEqual(forbid["error"]["code"], "FORBIDDEN")
        self.assertEqual(forbid["error"]["reason"], "CLOSED_LOOP_UNLINK_FORBIDDEN")

        # review profile 物理隔离：不新增工具且不透出 dag_summary / blocked_by / stalled_tasks / depends_on
        rev_tools = review_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertEqual({t["name"] for t in rev_tools}, {"workhub_context", "workhub_read"})
        rev_plan, err = call(review_server, "workhub_read", {
            "work": "studio", "target": "record", "kind": "plan", "ids": [pid], "view": "review",
        })
        self.assertFalse(err, rev_plan)
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, rev_plan["result"])
        rev_ctx, err = call(review_server, "workhub_context", {
            "work": "studio", "task": t2_id, "view": "review",
        })
        self.assertFalse(err, rev_ctx)
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, rev_ctx["result"])
            self.assertNotIn(forbidden, rev_ctx["result"]["task"])

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_record_read_without_kind_resolves_custom_id_via_index_and_enforces_review_isolation(self):
        from unittest.mock import patch
        # 在 studio 下放置自定义编号 issue（EXT-002），验证省略 kind 时通过 SQLite 索引反查
        issues_dir = self.root / "work/studio/issues"
        issues_dir.mkdir(parents=True, exist_ok=True)
        custom_meta = {
            "schema": 1,
            "id": "EXT-002",
            "kind": "issue",
            "rev": 1,
            "title": "自定义编号历史问题",
            "status": "open",
            "priority": "P2",
            "repos": [],
            "updated": "2026-01-01T00:00:00Z",
            "links": [],
        }
        (issues_dir / "EXT-002.md").write_text(
            "---\n" + json.dumps(custom_meta, ensure_ascii=False) + "\n---\n这是仅默认视角可见的正文细节。\n",
            encoding="utf-8",
        )

        server = build_server(root=self.root, profile="default")
        review_server = build_server(root=self.root, profile="review")

        def call(srv, name, arguments):
            reply = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        # 1. 默认 profile 省略 kind 可正常读取自定义 ID，以及与标准 ID 跨类型混查
        custom_res, err = call(server, "workhub_read", {"work": "studio", "target": "record", "ids": ["EXT-002"]})
        self.assertFalse(err, custom_res)
        self.assertEqual(custom_res["result"]["id"], "EXT-002")
        self.assertEqual(custom_res["result"]["title"], "自定义编号历史问题")

        mixed, err = call(server, "workhub_read", {
            "work": "studio", "target": "record", "ids": ["EXT-002", self.case_id],
        })
        self.assertFalse(err, mixed)
        self.assertEqual([item["id"] for item in mixed["result"]["items"]], ["EXT-002", self.case_id])

        # 2. 索引无命中或同 ID 命中多个 kind 时，返回 INVALID_INPUT 并提示显式传 kind
        missing, is_err = call(server, "workhub_read", {"work": "studio", "target": "record", "ids": ["NO-SUCH-999"]})
        self.assertTrue(is_err)
        self.assertEqual(missing["error"]["code"], "INVALID_INPUT")
        self.assertIn("kind", missing["error"]["message"])

        from workflow.mcp_tools import HomeWorkflowService
        with patch.object(HomeWorkflowService, "_lookup_record_kinds", return_value={"DUP-001": "AMBIGUOUS"}):
            ambig, is_err = call(server, "workhub_read", {"work": "studio", "target": "record", "ids": ["DUP-001"]})
        self.assertTrue(is_err)
        self.assertEqual(ambig["error"]["code"], "INVALID_INPUT")
        self.assertIn("kind", ambig["error"]["message"])

        # 3. review profile 下反查出非白名单 kind（issue）必须按 FORBIDDEN 拦截，绝不泄漏正文
        rev_denied, is_err = call(review_server, "workhub_read", {
            "work": "studio", "target": "record", "ids": ["EXT-002"],
        })
        self.assertTrue(is_err)
        self.assertEqual(rev_denied["error"]["code"], "FORBIDDEN")
        self.assertNotIn("正文细节", json.dumps(rev_denied, ensure_ascii=False))

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_verify_record_observation_mode_and_task_bound_regression(self):
        server = build_server(root=self.root, profile="default")

        def call(name, arguments):
            reply = server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        specs = {
            t["name"]: t
            for t in server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        }
        wprops = specs["workhub_record_write"]["inputSchema"]["properties"]
        self.assertIn("observation", wprops)
        self.assertIn("window", wprops)

        win = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z", "coverage": True}

        # 1. observation=True dry_run 预览通过，允许省略 id/cases/samples
        dry_obs, err = call("workhub_record_write", {
            "work": "studio",
            "kind": "verify",
            "action": "record",
            "observation": True,
            "env": "prod",
            "candidate": "v2.1.0",
            "summary": "inspection",
            "window": win,
            "dry_run": True,
        })
        self.assertFalse(err, dry_obs)
        self.assertTrue(dry_obs["dry_run"])
        self.assertIsNone(dry_obs["result"]["task"])
        self.assertEqual(dry_obs["result"]["env"], "prod")
        self.assertEqual(dry_obs["result"]["candidate"], "v2.1.0")
        self.assertEqual(dry_obs["result"]["window"], win)

        # 2. observation=True 无用例真实落盘（CLI 按 status=unknown 返回 INCOMPLETE 且真实落盘 VER-*）并可回读
        real_obs, err = call("workhub_record_write", {
            "work": "studio",
            "kind": "verify",
            "action": "record",
            "observation": True,
            "env": "prod",
            "candidate": "v2.1.0",
            "summary": "inspection",
            "window": win,
            "key": "obs-daily-1",
        })
        self.assertTrue(err, real_obs)
        self.assertEqual(real_obs["error"]["code"], "INCOMPLETE")
        ver_id = real_obs["result"]["id"]
        self.assertTrue(ver_id.startswith("VER-"))
        self.assertIsNone(real_obs["result"]["task"])
        self.assertEqual(real_obs["result"]["status"], "unknown")
        read_back, err = call("workhub_read", {"work": "studio", "target": "record", "ids": [ver_id]})
        self.assertFalse(err, read_back)
        self.assertEqual(read_back["result"]["candidate"], "v2.1.0")
        self.assertEqual(read_back["result"]["window"], win)

        # 2b. observation=True 带用例与通过样本真实落盘返回 ok=True, status=pass
        pass_obs, err = call("workhub_record_write", {
            "work": "studio",
            "kind": "verify",
            "action": "record",
            "observation": True,
            "env": "prod",
            "candidate": "v2.1.1",
            "cases": [f"{self.case_id}@1"],
            "samples": {f"{self.case_id}@1": {"status": "pass"}},
            "summary": "observation",
            "window": win,
        })
        self.assertFalse(err, pass_obs)
        self.assertTrue(pass_obs["result"]["id"].startswith("VER-"))
        self.assertIsNone(pass_obs["result"]["task"])
        self.assertEqual(pass_obs["result"]["status"], "pass")

        # 3. observation=True 缺 env / 缺 candidate / 缺 summary+cases / 误传 id 均拒绝
        no_env, is_err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "observation": True, "candidate": "v2.1.0", "summary": "inspection",
        })
        self.assertTrue(is_err)
        self.assertEqual(no_env["error"]["code"], "INVALID_INPUT")

        no_cand, is_err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "observation": True, "env": "prod", "summary": "inspection",
        })
        self.assertTrue(is_err)
        self.assertEqual(no_cand["error"]["code"], "INVALID_INPUT")

        no_sum, is_err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "observation": True, "env": "prod", "candidate": "v2.1.0",
        })
        self.assertTrue(is_err)
        self.assertEqual(no_sum["error"]["code"], "INVALID_INPUT")

        with_id, is_err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "observation": True, "id": "TASK-0123456789ab",
            "env": "prod", "candidate": "v2.1.0", "summary": "inspection",
        })
        self.assertTrue(is_err)
        self.assertEqual(with_id["error"]["code"], "INVALID_INPUT")

        # 4. 非 observation 模式保持严格校验（缺 id/cases/samples 拒，正常 task-bound 回归通过）
        bad_normal, is_err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "env": "prod", "candidate": "v2.1.0", "summary": "inspection",
        })
        self.assertTrue(is_err)
        self.assertEqual(bad_normal["error"]["code"], "INVALID_INPUT")

        task_res, err = call("workhub_record_write", {
            "work": "studio", "kind": "task", "action": "create",
            "title": "常规 verify 回归任务", "task_type": "quick",
            "links": [f"{self.case_id}@1"],
        })
        self.assertFalse(err, task_res)
        tid = task_res["result"]["id"]
        normal_ver, err = call("workhub_record_write", {
            "work": "studio", "kind": "verify", "action": "record",
            "id": tid, "cases": [f"{self.case_id}@1"],
            "samples": {f"{self.case_id}@1": {"status": "pass"}},
            "env": "local", "candidate": "v1.0.0", "summary": "smoke",
        })
        self.assertFalse(err, normal_ver)
        self.assertEqual(normal_ver["result"]["task"], tid)
        self.assertEqual(normal_ver["result"]["status"], "pass")

    def test_general_pack_and_pack_descriptions_exposed_via_mcp(self):
        server = build_server(root=self.root, profile="default")

        def call(name, arguments):
            reply = server.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        # 1. workhub_resolve 返回的 available_packs 覆盖仓内全部 Pack，每项含非空 description 与 requires_resource
        resolved, err = call("workhub_resolve", {})
        self.assertFalse(err, resolved)
        packs_by_name = {p["name"]: p for p in resolved["result"]["available_packs"]}
        has_general = (ROOT / "packs/general/workflow.json").is_file()
        self.assertIn("coding", packs_by_name)
        if has_general:
            self.assertIn("general", packs_by_name)
        for name, item in packs_by_name.items():
            self.assertTrue(isinstance(item.get("description"), str) and item["description"].strip(), name)
            self.assertIsInstance(item.get("requires_resource"), bool, name)
        if has_general:
            self.assertFalse(packs_by_name["general"]["requires_resource"])
        self.assertTrue(packs_by_name["coding"]["requires_resource"])

        # 2. workhub_init 的 MCP tool schema pack 描述动态拼接各 Pack 语义说明
        tools = {
            t["name"]: t
            for t in server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        }
        pack_prop = tools["workhub_init"]["inputSchema"]["properties"]["pack"]
        self.assertEqual(set(pack_prop["enum"]), set(packs_by_name))
        for name, item in packs_by_name.items():
            self.assertIn(f"{name}（", pack_prop["description"])
            self.assertIn(item["description"].rstrip("。"), pack_prop["description"])
        if "training" in packs_by_name:
            self.assertIn("非 AI 模型训练", pack_prop["description"])

        # 3. 通过 workhub_init(pack="general", no_repo=True) 初始化无仓工作空间并获取上下文
        if has_general:
            inited, err = call("workhub_init", {"work": "study-mcp", "pack": "general", "no_repo": True})
            self.assertFalse(err, inited)
            self.assertEqual(inited["work"], "study-mcp")
            ctx, err = call("workhub_context", {"work": "study-mcp"})
            self.assertFalse(err, ctx)
            self.assertEqual(ctx["work"], "study-mcp")
            self.assertEqual(ctx["result"]["pack"], "general")

    def test_draft_plan_guard_mcp_diagnostics_unlock_and_review_isolation(self):
        """MCP 层回归：draft Plan 防抢跑诊断透传真实 plan_id/rev、confirm 后解锁、review profile 零泄漏。"""
        server = build_server(root=self.root, profile="default")
        review_server = build_server(root=self.root, profile="review")

        def call(srv, name, arguments):
            reply = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        target_work = "study-guard"
        if (ROOT / "packs/general/workflow.json").is_file():
            inited, err = call(server, "workhub_init", {"work": target_work, "pack": "general", "no_repo": True})
            self.assertFalse(err, inited)
            create_extra = {}
        else:
            repo_dir = self.base / "mcp-guard-repo"
            repo_dir.mkdir()
            wt_base = self.base / "mcp-guard-wts"
            wt_base.mkdir()
            self._wf("init", target_work, "--pack", "coding", "--repo-path", f"api={repo_dir}", "--worktree-dir", str(wt_base))
            create_extra = {"repos": ["api"], "task_type": "review"}

        plan, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "plan", "action": "create",
            "title": "MCP 草稿防抢跑方案", "body": "## 目标\n- 等确认后再开工",
            **({"repos": create_extra["repos"]} if "repos" in create_extra else {}),
        })
        self.assertFalse(err, plan)
        pid = plan["result"]["id"]

        t1, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "task", "action": "create",
            "title": "MCP 草稿子任务", "links": [pid], **create_extra,
        })
        self.assertFalse(err, t1)
        t1_id = t1["result"]["id"]

        # draft 阶段：dashboard.dag 归入 blocked_tasks 且不标 stalled，search(ready=True) 为空
        dash, err = call(server, "workhub_read", {"work": target_work, "target": "dashboard"})
        self.assertFalse(err, dash)
        self.assertEqual(dash["result"]["dag"]["ready_tasks"], [])
        self.assertEqual(dash["result"]["dag"]["stalled_tasks"], [])
        self.assertFalse(dash["result"]["dag"]["escalation_needed"])
        self.assertEqual(dash["result"]["dag"]["blocked_tasks"][0]["id"], t1_id)
        self.assertEqual(dash["result"]["dag"]["blocked_tasks"][0]["blocked_by"][0]["reason"], "plan_unconfirmed")

        ready_res, err = call(server, "workhub_read", {"work": target_work, "target": "search", "ready": True})
        self.assertFalse(err, ready_res)
        self.assertEqual(ready_res["result"]["items"], [])

        # task check 投影 plan_unconfirmed 诊断并透传真实 plan_id 与 rev
        chk, is_err = call(server, "workhub_task_action", {"work": target_work, "action": "check", "task_id": t1_id})
        self.assertTrue(is_err)
        self.assertIn(f"plan:{pid}:plan_unconfirmed", chk["result"]["gaps"])
        self.assertEqual(chk["result"]["blocked_by"][0]["id"], pid)
        self.assertTrue(any(
            d.get("code") == "plan_unconfirmed"
            and d.get("mcp_tool") == "workhub_record_write"
            and d.get("mcp_args", {}).get("action") == "confirm"
            and d.get("mcp_args", {}).get("id") == pid
            and d.get("mcp_args", {}).get("rev") == 1
            for d in chk["result"]["diagnostics"]
        ), chk["result"]["diagnostics"])
        self.assertTrue(any(
            a.get("action") == "confirm_plan"
            and a.get("mcp_tool") == "workhub_record_write"
            and a.get("mcp_args", {}).get("id") == pid
            and a.get("mcp_args", {}).get("rev") == 1
            for a in chk["result"]["next_actions"]
        ), chk["result"]["next_actions"])

        # review profile 盲审隔离零泄漏
        rev_plan, err = call(review_server, "workhub_read", {
            "work": target_work, "target": "record", "kind": "plan", "ids": [pid], "view": "review",
        })
        self.assertFalse(err, rev_plan)
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, rev_plan["result"])
        rev_ctx, err = call(review_server, "workhub_context", {
            "work": target_work, "task": t1_id, "view": "review",
        })
        self.assertFalse(err, rev_ctx)
        for forbidden in ("dag_summary", "blocked_by", "stalled_tasks", "escalation_needed", "depends_on"):
            self.assertNotIn(forbidden, rev_ctx["result"])
            self.assertNotIn(forbidden, rev_ctx["result"]["task"])

        # confirm 方案后立即解锁
        _, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "plan", "action": "confirm", "id": pid, "rev": 1,
        })
        self.assertFalse(err)
        ready_after, err = call(server, "workhub_read", {"work": target_work, "target": "search", "ready": True})
        self.assertFalse(err, ready_after)
        self.assertEqual([x["id"] for x in ready_after["result"]["items"]], [t1_id])
        done, err = call(server, "workhub_task_action", {
            "work": target_work, "action": "complete", "task_id": t1_id, "rev": 1, "conclusion": "确认后正常结案",
        })
        self.assertFalse(err, done)
        self.assertEqual(done["result"]["status"], "done")

    def test_resource_add_via_mcp_guards_and_review_isolation(self):
        """MCP 端到端回归：workhub_record_write(kind='resource', action='add') 覆盖 dry_run、reference/active、幂等、参数校验、防提权与 review 隔离。"""
        server = build_server(root=self.root, profile="default")
        review_server = build_server(root=self.root, profile="review")

        def call(srv, name, arguments):
            reply = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return self._tool_payload(reply)

        # 1. Schema 与授权敏感提示核验
        tools = {
            t["name"]: t
            for t in server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        }
        wspec = tools["workhub_record_write"]
        wprops = wspec["inputSchema"]["properties"]
        self.assertIn("add", wprops["action"]["enum"])
        self.assertIn("dir_path", wprops)
        self.assertIn("授权敏感", wspec["description"])
        self.assertIn("reference", wspec["description"])
        self.assertIn("active", wspec["description"])
        self.assertIn("确认", wprops["dir_path"]["description"])
        self.assertIn("确认", wprops["mode"]["description"])

        review_tools = {
            t["name"]
            for t in review_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        }
        self.assertNotIn("workhub_record_write", review_tools)

        # 2. 初始化一般 Work 并准备目录
        ref_parent = self.base / "mcp-ref-tree"
        ref_dir = ref_parent / "docs"
        ref_child = ref_dir / "nested"
        ref_child.mkdir(parents=True)
        act_dir = self.base / "mcp-active-out"
        act_dir.mkdir()

        target_work = "mcp-res-add"
        if (ROOT / "packs/general/workflow.json").is_file():
            inited, err = call(server, "workhub_init", {"work": target_work, "pack": "general", "no_repo": True})
            self.assertFalse(err, inited)
        else:
            repo_dir = self.base / "mcp-res-repo"
            repo_dir.mkdir()
            self._wf("init", target_work, "--pack", "coding", "--ref-path", f"api={repo_dir}")

        # 3. dry_run 预览（不写盘）
        dry, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "resource", "action": "add",
            "dir_path": f"refdocs={ref_dir}", "mode": "reference", "rev": 1, "dry_run": True,
        })
        self.assertFalse(err, dry)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["result"]["rev"], 2)
        self.assertEqual(dry["result"]["resource"]["mode"], "reference")
        wmeta = json.loads((self.root / f"work/{target_work}/config/work.json").read_text(encoding="utf-8"))
        self.assertEqual(wmeta["rev"], 1)

        # 4. 正式追加 reference 目录 + 幂等键重放
        added_ref, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "resource", "action": "add",
            "dir_path": f"refdocs={ref_dir}", "mode": "reference", "rev": 1, "key": "mcp-add-ref-1",
        })
        self.assertFalse(err, added_ref)
        self.assertEqual(added_ref["result"]["rev"], 2)
        self.assertFalse(added_ref["result"]["replayed"])

        replayed, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "resource", "action": "add",
            "dir_path": f"refdocs={ref_dir}", "mode": "reference", "rev": 1, "key": "mcp-add-ref-1",
        })
        self.assertFalse(err, replayed)
        self.assertTrue(replayed["result"]["replayed"])
        self.assertEqual(replayed["result"]["rev"], 2)

        # 5. 正式追加 active 目录，context 可见且 output_dirs 同步暴露
        added_act, err = call(server, "workhub_record_write", {
            "work": target_work, "kind": "resource", "action": "add",
            "dir_path": f"outputs={act_dir}", "mode": "active", "rev": 2,
        })
        self.assertFalse(err, added_act)
        self.assertEqual(added_act["result"]["rev"], 3)
        ctx, err = call(server, "workhub_context", {"work": target_work})
        self.assertFalse(err, ctx)
        res_by_alias = {r["alias"]: r for r in ctx["result"]["resources"]}
        self.assertEqual(res_by_alias["refdocs"]["mode"], "reference")
        self.assertEqual(res_by_alias["outputs"]["mode"], "active")
        self.assertTrue(any(d["alias"] == "outputs" for d in ctx["result"].get("output_dirs", [])))

        # 6. 参数校验失败（缺 mode / 非法 mode / 缺 dir_path / 缺 rev / 多余字段）
        for bad_args in (
            {"work": target_work, "kind": "resource", "action": "add", "dir_path": f"x={act_dir}", "rev": 3},
            {"work": target_work, "kind": "resource", "action": "add", "dir_path": f"x={act_dir}", "mode": "write", "rev": 3},
            {"work": target_work, "kind": "resource", "action": "add", "mode": "reference", "rev": 3},
            {"work": target_work, "kind": "resource", "action": "add", "dir_path": f"x={act_dir}", "mode": "reference"},
            {"work": target_work, "kind": "resource", "action": "add", "dir_path": f"x={act_dir}", "mode": "reference", "rev": 3, "title": "extra"},
        ):
            bad_res, is_err = call(server, "workhub_record_write", bad_args)
            self.assertTrue(is_err, bad_args)
            self.assertEqual(bad_res["error"]["code"], "INVALID_INPUT", (bad_args, bad_res))

        # 7. 防提权拦截（reference 子目录与父目录以 active 追加全部 FORBIDDEN）
        for esc_path in (ref_dir, ref_child, ref_parent):
            esc, is_err = call(server, "workhub_record_write", {
                "work": target_work, "kind": "resource", "action": "add",
                "dir_path": f"esc={esc_path}", "mode": "active", "rev": 3,
            })
            self.assertTrue(is_err, (esc_path, esc))
            self.assertEqual(esc["error"]["code"], "FORBIDDEN", (esc_path, esc))

        # 8. review profile 物理禁用写工具（协议层直接拒绝 -32602，服务层直调亦返回 FORBIDDEN）
        from workflow.mcp_tools import HomeWorkflowService
        rpc_blocked = review_server.handle_message({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "workhub_record_write",
                "arguments": {
                    "work": target_work, "kind": "resource", "action": "add",
                    "dir_path": f"ok={self.unregistered_dir}", "mode": "reference", "rev": 3,
                },
            },
        })
        self.assertEqual(rpc_blocked["error"]["code"], -32602)
        svc_blocked = HomeWorkflowService(root=self.root, profile="review").dispatch(
            "workhub_record_write",
            {
                "work": target_work, "kind": "resource", "action": "add",
                "dir_path": f"ok={self.unregistered_dir}", "mode": "reference", "rev": 3,
            },
        )
        self.assertFalse(svc_blocked["ok"])
        self.assertEqual(svc_blocked["error"]["code"], "FORBIDDEN")

    def test_clean_subprocess_env_preserves_remote_git_auth_and_strips_secrets(self):
        from unittest.mock import patch
        from workflow.mcp_tools import _clean_subprocess_env

        fake_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/fake-home",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "GH_CONFIG_DIR": "/tmp/gh-config",
            "XDG_CONFIG_HOME": "/tmp/xdg-config",
            "HTTP_PROXY": "http://proxy.local:8080",
            "HTTPS_PROXY": "http://proxy.local:8443",
            "ALL_PROXY": "socks5://proxy.local:1080",
            "NO_PROXY": "localhost,127.0.0.1",
            "http_proxy": "http://proxy.local:8080",
            "https_proxy": "http://proxy.local:8443",
            "all_proxy": "socks5://proxy.local:1080",
            "no_proxy": "localhost",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "WF_WORK": "unexpected",
            "WF_TASK": "TASK-123456789abc",
            "OPENAI_API_KEY": "sk-dummy-value",
            "GITHUB_TOKEN": "ghp_dummy_value",
            "AWS_SECRET_ACCESS_KEY": "dummy-secret",
        }
        with patch.dict(os.environ, fake_env, clear=True):
            cleaned = _clean_subprocess_env(self.root)

        self.assertNotIn("GIT_CONFIG_GLOBAL", cleaned)
        self.assertEqual(cleaned["WF_HOME_ROOT"], str(self.root))
        self.assertEqual(cleaned["PYTHONNOUSERSITE"], "1")
        self.assertEqual(cleaned["PYTHONDONTWRITEBYTECODE"], "1")
        for key in (
            "SSH_AUTH_SOCK", "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        ):
            self.assertEqual(cleaned.get(key), fake_env[key], key)
        for stripped in ("WF_WORK", "WF_TASK", "OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"):
            self.assertNotIn(stripped, cleaned, stripped)


if __name__ == "__main__":
    unittest.main()
