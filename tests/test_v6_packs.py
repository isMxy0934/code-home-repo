"""验证 V6 微内核与领域包：声明式 workflow.json、增量合并、Resource 泛化、无仓 Work、产物快照防篡改与全链路健壮性。"""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from _fast_cli import run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow import artifacts, cli, core, packs as wf_packs, registry  # noqa: E402
import project as wf_project  # noqa: E402


class V6PacksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "home"
        self.root.mkdir()
        for item in ("AGENTS.md", "README.md", ".gitignore", "wf", ".agents", "docs", "examples", "packs", "scripts", "site"):
            src = ROOT / item
            if src.is_dir():
                shutil.copytree(src, self.root / item, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            elif src.exists():
                shutil.copy2(src, self.root / item)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("WF_")}
        self.env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def run_wf(self, *args, payload=None, code=0, cwd=None, env=None):
        p = run_wf(self.root, args, payload=payload, cwd=cwd or self.root, env=env or self.env, timeout=20)
        self.assertEqual(p.returncode, code, (args, p.stdout[:1500], p.stderr))
        return json.loads(p.stdout)

    def test_coding_pack_single_source_of_truth_and_no_redundant_flags(self):
        # registry.py 不再硬编码重复的 Python 版 coding 定义，唯一事实源为 packs/coding/workflow.json
        self.assertNotIn("coding", registry._WORKFLOWS)
        raw = json.loads((ROOT / "packs/coding/workflow.json").read_text(encoding="utf-8"))
        for tname, tcfg in raw["task_types"].items():
            for forbidden in ("supports_gate", "supports_review", "supports_deployment", "supports_replay", "check_extra_cases"):
                self.assertNotIn(forbidden, tcfg, f"coding/{tname} 不应暴露内部开关 {forbidden}")

        loaded = wf_packs.pack_workflow("coding", root=ROOT)
        self.assertEqual(loaded, registry.default_workflow())
        self.assertEqual(loaded.pack, "coding")
        self.assertEqual(loaded.default_task_type, "delivery")
        self.assertEqual(set(loaded.task_types), {"delivery", "replay", "review", "investigation"})

        delivery = loaded.task_type("delivery")
        self.assertTrue(delivery.has_prepare("classify_coding_risk"))
        self.assertTrue(delivery.has_guard("git_gate"))
        self.assertTrue(delivery.has_guard("code_review"))
        self.assertFalse(hasattr(delivery, "supports_gate"))
        self.assertFalse(hasattr(delivery, "uses_coding_risk"))
        self.assertFalse(hasattr(delivery, "check_extra_cases"))

        replay = loaded.task_type("replay")
        self.assertTrue(replay.has_prepare("classify_coding_risk"))
        self.assertTrue(replay.has_guard("metric_pass"))
        self.assertFalse(replay.has_guard("git_gate"))

        for tname, tspec in loaded.task_types.items():
            for sname, sspec in tspec.stages.items():
                for skill in sspec.skills:
                    resolved = wf_packs.resolve_skill_path(skill, {"name": "demo", "pack": "coding"}, root=ROOT)
                    self.assertIsNotNone(resolved, f"coding/{tname}/{sname} 缺少 Skill: {skill}")
        # 根目录 .agents/skills 仅保留 5 个跨领域公共 Skills，纯研发 Skills 全部归入 packs/coding/skills
        core_skill_names = sorted(p.name for p in (ROOT / ".agents/skills").iterdir() if p.is_dir())
        self.assertEqual(core_skill_names, ["wf-finish", "wf-grill", "wf-onboarding", "wf-plan", "wf-retro"])
        coding_skill_names = sorted(p.name for p in (ROOT / "packs/coding/skills").iterdir() if p.is_dir())
        self.assertIn("wf-develop", coding_skill_names)
        self.assertIn("wf-code-review", coding_skill_names)
        self.assertEqual(
            wf_packs.resolve_skill_path("wf-develop", {"name": "demo", "pack": "coding"}, root=ROOT)["scope"],
            "pack",
        )
        # 非 coding Work 不应自动解析到 coding 专属 Skill
        self.assertIsNone(wf_packs.resolve_skill_path("wf-develop", {"name": "studio", "pack": "media"}, root=ROOT))

        # 验证 coding/review 与 coding/investigation 关联 CASE@1 时 requirements 仍只要求 conclusion
        for tname in ("review", "investigation"):
            sample_task = {"type": tname, "level": "light", "status": "accepted",
                           "repos": ["app"], "cases": ["CASE-demo@1"], "risk_factors": []}
            self.assertEqual(loaded.task_type(tname).requirements_fn(sample_task), ["conclusion"])

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含未定稿 packs/media")
    def test_builtin_media_pack_assets_and_checklist_template(self):
        loaded = wf_packs.pack_workflow("media", root=ROOT)
        self.assertEqual(loaded.default_task_type, "content")
        self.assertEqual(set(loaded.task_types), {"content", "quick"})
        self.assertEqual(loaded.task_type("content").initial_stage, "drafting")
        self.assertEqual(loaded.task_type("content").stage_aliases, {"briefing": "drafting"})
        self.assertEqual(
            set(loaded.immutable_guards.get("content", ())),
            {"no_blocker", "artifact_digest", "human_signoff"},
        )
        self.assertFalse(loaded.task_type("content").has_prepare("classify_coding_risk"))
        self.assertIn("pin_artifact_digest", loaded.task_type("content").stages["reviewing"].enter_prepare)
        for tname, tspec in loaded.task_types.items():
            for sname, sspec in tspec.stages.items():
                for skill in sspec.skills:
                    resolved = wf_packs.resolve_skill_path(skill, {"name": "studio", "pack": "media"}, root=ROOT)
                    self.assertIsNotNone(resolved, f"media/{tname}/{sname} 缺少 Skill: {skill}")

        discovered = {
            s["name"] for s in wf_packs.discover_work_skills({"name": "studio", "pack": "media"}, root=ROOT)
            if s["scope"] == "pack"
        }
        self.assertEqual(
            discovered,
            {
                "media-ideate", "media-draft", "media-produce", "media-review",
                "media-check", "media-style-extract", "media-review-metrics",
            },
        )
        # 多行 YAML 块标量 description（>- / |）必须正确解析，不返回符号本身
        folded_dir = self.root / "work/studio/skills/style-folded"
        folded_dir.mkdir(parents=True, exist_ok=True)
        (folded_dir / "SKILL.md").write_text(
            "---\nname: style-folded\ndescription: >-\n  第一行折叠描述\n  第二行补充\nversion: 1.0\n---\n# body\n",
            encoding="utf-8",
        )
        folded_hit = wf_packs.resolve_skill_path("style-folded", {"name": "studio", "pack": "media"}, root=self.root)
        self.assertEqual(folded_hit["description"], "第一行折叠描述 第二行补充")
        self.assertEqual(folded_hit["scope"], "work")
        literal_dir = self.root / "work/studio/skills/style-literal"
        literal_dir.mkdir(parents=True, exist_ok=True)
        (literal_dir / "SKILL.md").write_text(
            "---\nname: style-literal\ndescription: >2- # comment\n\n  首行说明\n  保留字面 \"fast\"\n---\n",
            encoding="utf-8",
        )
        literal_hit = wf_packs.resolve_skill_path("style-literal", {"name": "studio", "pack": "media"}, root=self.root)
        self.assertEqual(literal_hit["description"], '首行说明 保留字面 "fast"')

        # 默认 checklist-v1 模板可直接喂给 case create --input -，media-check 明确签收路径
        tpl = ROOT / "packs/media/checklist.template.json"
        self.assertTrue(tpl.is_file())
        tpl_data = json.loads(tpl.read_text(encoding="utf-8"))
        self.assertEqual(tpl_data["rules"], {"runner": "checklist-v1"})
        self.assertTrue(tpl_data["body"].strip())
        check_skill = (ROOT / "packs/media/skills/media-check/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("./wf task signoff", check_skill)
        self.assertIn("./wf case publish", check_skill)
        self.assertIn("./wf task link", check_skill)

        # 标准长内容（content）必经大纲确认，禁止保留 outline_gate / 跳过大纲直出口子
        for rel in (
            "packs/media/rules.md",
            "packs/media/rules.template.md",
            "packs/media/README.md",
            "packs/media/skills/media-draft/SKILL.md",
            "packs/media/skills/media-review/SKILL.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for forbidden in ("outline_gate", "跳过大纲", "直接出稿"):
                self.assertNotIn(forbidden, text, f"{rel} 不得保留 {forbidden}")
        draft_skill = (ROOT / "packs/media/skills/media-draft/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("./wf plan confirm", draft_skill)

        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        # Work 级 workflow.json 不得削弱 media/content 不可降级门禁或删除 content 类型
        wf_override = self.root / "work/studio/config/workflow.json"
        wf_override.write_text(json.dumps({
            "schema": 1,
            "task_types": {"content": {"complete_guards": ["no_blocker", "artifact_digest"]}},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "doctor", code=2)["error"]["code"], "INVALID_DATA")
        wf_override.write_text(json.dumps({
            "schema": 1,
            "default_task_type": "quick",
            "task_types": {"content": None},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "doctor", code=2)["error"]["code"], "INVALID_DATA")
        wf_override.unlink()

        created = self.run_wf("--work", "studio", "case", "create", "--title", "默认质检清单",
                              "--input", "-", payload=tpl.read_text(encoding="utf-8"))["result"]
        self.assertEqual(created["rules"], {"runner": "checklist-v1"})

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含未定稿 packs/media")
    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_media_pack_scoped_strictly_to_text_image_no_video_branches(self):
        # 1. packs/media 核心文档明确限定纯图文边界并声明不含视频/音画制作
        for rel in ("packs/media/README.md", "packs/media/rules.md", "packs/media/rules.template.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("纯图文", text, f"{rel} 必须明确限定纯图文")
            self.assertIn("不含视频/音画制作", text, f"{rel} 必须明确排除视频/音画制作")

        # 2. 规则、技能与质检模板彻底移除视频/音画制作与质检分支
        media_docs = [
            ROOT / "packs/media/README.md",
            ROOT / "packs/media/rules.md",
            ROOT / "packs/media/rules.template.md",
            ROOT / "packs/media/checklist.template.json",
            *sorted((ROOT / "packs/media/skills").glob("*/SKILL.md")),
        ]
        forbidden_video_terms = (
            "视频专项", "视频/音画类", "文章 / 视频", "时间轴分镜表", "大纲/脚本",
            "分镜", "响度", "黑帧", "静音段", "静音死段", "字幕时间轴", "帧率", "完播",
        )
        for path in media_docs:
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT)
            for term in forbidden_video_terms:
                self.assertNotIn(term, text, f"{rel} 不得保留视频制作/质检项: {term}")

        # 3. 质检模板聚焦纯图文核验项，不含视频/音画/字幕条目
        tpl_body = json.loads((ROOT / "packs/media/checklist.template.json").read_text(encoding="utf-8"))["body"]
        for required in ("大纲", "AI", "禁词", "隐私", "配图", "零断链", "零孤图", "多平台排版"):
            self.assertIn(required, tpl_body)
        for forbidden in ("视频", "音画", "字幕"):
            self.assertNotIn(forbidden, tpl_body)

        # 4. 保留一手文字素材采集技能（baoyu-skills 10 项精选不变）
        vendor = json.loads((ROOT / "packs/media/vendor-skills.json").read_text(encoding="utf-8"))
        baoyu = next(s for s in vendor["skills"] if s["id"] == "baoyu-skills")
        self.assertEqual(len(baoyu["subpaths"]), 10)
        self.assertIn("skills/baoyu-youtube-transcript", baoyu["subpaths"])
        self.assertIn("skills/baoyu-podcast-summary", baoyu["subpaths"])

        # 5. 根目录 README 不再将 media Pack 描述为视频脚本
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("纯图文内容创作", readme)
        self.assertNotIn("视频脚本", readme)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_no_repo_init_clean_resources_status_worktree_and_dashboard(self):
        init = self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        self.assertEqual(init["result"]["pack"], "media")
        self.assertEqual(init["result"]["repos"], [])

        # init --no-repo 生成干净 config/resources.json，不生成 repos.json / env/README.md
        res_path = self.root / "work/studio/config/resources.json"
        self.assertTrue(res_path.is_file())
        self.assertFalse((self.root / "work/studio/config/repos.json").exists())
        self.assertFalse((self.root / "work/studio/env/README.md").exists())
        res_cfg = json.loads(res_path.read_text(encoding="utf-8"))
        self.assertEqual(res_cfg["resources"], [])
        self.assertNotIn("branchPolicy", res_cfg)
        self.assertNotIn("worktreeBaseDir", res_cfg)

        # status.sh 与 worktree.sh 兼容 --no-repo，不再崩溃退出
        st = self.run_wf("--work", "studio", "status")
        self.assertTrue(st["ok"])
        self.assertIn("无 Git 仓库模式", st["result"]["summary"])
        wt = self.run_wf("--work", "studio", "worktree", "list")
        self.assertTrue(wt["ok"])
        self.assertIn("未配置 Git 仓库", wt["result"]["summary"])

        # dashboard 按 wf.entities 过滤：media 不显示空 issue 栏
        dash = self.run_wf("--work", "studio", "dashboard")["result"]
        self.assertNotIn("issue", dash)
        self.assertIn("task", dash)
        self.assertIn("plan", dash)
        self.assertIn("idea", dash)

        # 1. doctor 返回非零但 resources.json 正常时：status.sh 正常输出、无 Traceback，且退出码精确等于 doctor_rc
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {"quick": {"stages": {"producing": {"label": "制作", "allow_complete": True, "skills": ["typo-skill"]}}}},
        }), encoding="utf-8")
        p_doc = subprocess.run(
            ["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root)],
            cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True,
        )
        self.assertEqual(p_doc.returncode, 1)
        p_status_doc = subprocess.run(
            ["bash", str(self.root / "scripts/status.sh")],
            cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True,
        )
        self.assertEqual(p_status_doc.returncode, p_doc.returncode)
        self.assertNotIn("Traceback", p_status_doc.stderr)
        self.assertIn("无 Git 仓库模式", p_status_doc.stdout)
        (self.root / "work/studio/config/workflow.json").unlink()

        # 2. 畸形资源条目：status.sh 不得抛出 KeyError/Traceback，且保留 doctor_rc
        (self.root / "work/studio/config/resources.json").write_text('{"resources":[{"bad":1}]}\n', encoding="utf-8")
        p_malformed = subprocess.run(
            ["bash", str(self.root / "scripts/status.sh")],
            cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True,
        )
        self.assertEqual(p_malformed.returncode, 1)
        self.assertNotIn("Traceback", p_malformed.stderr)
        self.assertIn("跳过字段不完整的资源条目", p_malformed.stderr)

        # 3. 直接调用 worktree.sh（无 WF_ALIASES）：
        #    (a) 无仓 Work 含未登记 git 条目时按 work.json.repos=[] 过滤，不暴露未登记 git 条目，list/prune 退出 0
        unreg_git = self.base / "unreg-wt-git"
        unreg_git.mkdir()
        (self.root / "work/studio/config/resources.json").write_text(json.dumps({
            "resources": [{
                "alias": "ghost", "name": "unreg-wt-git", "kind": "git", "mode": "active",
                "path": str(unreg_git), "remote": "https://example.invalid/g.git",
                "defaultBranch": "main", "contextFiles": [],
            }]
        }), encoding="utf-8")
        for subcmd in ("list", "prune"):
            p_wt = subprocess.run(
                ["bash", str(self.root / "scripts/worktree.sh"), subcmd],
                cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True,
            )
            self.assertEqual(p_wt.returncode, 0, (subcmd, p_wt.stdout, p_wt.stderr))
            self.assertNotIn("unreg-wt-git", p_wt.stdout)
            self.assertIn("未配置 Git 仓库", p_wt.stdout)
        #    同样，直接调用 status.sh（无 WF_ALIASES）也不暴露未登记 git 条目到仓库表
        p_st_filtered = subprocess.run(
            ["bash", str(self.root / "scripts/status.sh")],
            cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True,
        )
        self.assertEqual(p_st_filtered.returncode, 0)
        self.assertNotIn("Traceback", p_st_filtered.stderr)
        status_body = p_st_filtered.stdout.partition("工作流检查")[2]
        self.assertIn("无 Git 仓库模式", status_body)
        self.assertNotIn("unreg-wt-git", status_body)
        self.assertNotIn("ghost", status_body)

        #    (b) 非无仓空仓库 Work（缺少 work.json 且 repos: []）：worktree.sh list/prune 必须退出 1
        bad_empty = self.root / "work/legacy-empty/config"
        bad_empty.mkdir(parents=True)
        (bad_empty / "repos.json").write_text('{"baseDir":"/tmp","worktreeBaseDir":"/tmp/wt","repos":[]}\n', encoding="utf-8")
        for subcmd in ("list", "prune"):
            p_err = subprocess.run(
                ["bash", str(self.root / "scripts/worktree.sh"), subcmd],
                cwd=self.root, env=dict(self.env, WF_WORK="legacy-empty"), capture_output=True, text=True,
            )
            self.assertEqual(p_err.returncode, 1, (subcmd, p_err.stdout, p_err.stderr))
            self.assertIn("No repositories configured", p_err.stderr)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_media_observing_preserves_signoff_and_non_code_gaps(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        doc = self.run_wf("--work", "studio", "doctor", "--strict")
        self.assertEqual(doc["result"]["project"]["errors"], [])
        self.assertEqual(doc["result"]["project"]["warnings"], [])

        # media 未启用 issue 原语 -> issue record 必须被拒绝
        no_issue = self.run_wf("--work", "studio", "issue", "record", "--title", "测试", code=2)
        self.assertEqual(no_issue["error"]["code"], "INVALID_STATE")

        task = self.run_wf("--work", "studio", "task", "create", "--title", "第一期视频")["result"]
        tid = task["id"]
        self.assertEqual(task["level"], "light")
        self.assertEqual(task["risk_factors"], [])

        # 非代码阶段不可结案时，返回通用 stage_not_completable 而非 Coding 专属 not_verifying
        early_chk = self.run_wf("--work", "studio", "task", "check", tid, code=4)["result"]
        self.assertIn("stage_not_completable", early_chk["gaps"])
        self.assertNotIn("not_verifying", early_chk["gaps"])

        plan = self.run_wf("--work", "studio", "plan", "create", "--title", "脚本",
                           "--input", "-", payload=json.dumps({"body": "# 脚本\n三幕结构"}))["result"]
        self.run_wf("--work", "studio", "plan", "confirm", plan["id"], "--rev", "1")
        case = self.run_wf("--work", "studio", "case", "create", "--title", "质检",
                           "--input", "-", payload=json.dumps({"body": "核对", "rules": {"runner": "checklist-v1"}}))["result"]
        self.run_wf("--work", "studio", "case", "publish", case["id"], "--rev", "1")
        cref = f"{case['id']}@1"

        draft_file = self.root / "work/studio/drafts/ep01:cut.md"
        draft_file.parent.mkdir(parents=True)
        draft_file.write_text("# 第一期终稿 v1\n", encoding="utf-8")

        # content 初始阶段已为 drafting，重复传入 drafting 或历史别名 briefing 幂等保持 rev=1
        self.assertEqual(
            self.run_wf("--work", "studio", "task", "advance", tid, "--stage", "briefing", "--rev", "1")["result"]["status"],
            "drafting",
        )
        blocked_prod = self.run_wf("--work", "studio", "task", "advance", tid, "--stage", "producing", "--rev", "1", code=4)
        self.assertEqual(blocked_prod["error"]["code"], "INCOMPLETE")

        self.run_wf("--work", "studio", "task", "link", tid, "--link", plan["id"], "--link", cref, "--rev", "1")
        self.run_wf("--work", "studio", "task", "advance", tid, "--stage", "producing", "--rev", "2")
        # 含冒号本地文件名可正常通过 enter_prepare: pin_artifact_digest 锁定
        adv = self.run_wf("--work", "studio", "task", "advance", tid, "--stage", "reviewing",
                          "--artifact", "drafts/ep01:cut.md", "--rev", "3")["result"]
        self.assertTrue(adv["artifact_digest"].startswith("art-"))
        self.assertEqual(adv["artifacts"], ["drafts/ep01:cut.md"])
        self.assertIn("mtime_ns", adv["artifact_files"][0])

        # 登记 checklist-v1 质检通过并完成人工签收
        self.run_wf("--work", "studio", "verify", "record", "--task", tid, "--candidate", adv["candidate"],
                    "--case", cref, "--input", "-", payload=json.dumps({"samples": {cref: {"status": "pass"}}}))
        chk = self.run_wf("--work", "studio", "task", "check", tid, code=4)["result"]
        self.assertEqual(chk["gaps"], [f"{cref}:needs_confirmation"])
        review_digest = chk["review_digest"]
        rfile = self.root / f"work/studio/config/reviews/{tid}.json"
        rfile.parent.mkdir(parents=True, exist_ok=True)
        rfile.write_text(json.dumps({"digest": review_digest}), encoding="utf-8")

        # 关键回归：media/content 在 reviewing 签收后进入 observing，不得被 Coding 风险引擎强升 standard / 递增 scope_rev
        obs = self.run_wf("--work", "studio", "task", "advance", tid, "--stage", "observing", "--rev", "4")["result"]
        self.assertEqual(obs["status"], "observing")
        self.assertEqual(obs["level"], "light")
        self.assertEqual(obs["risk_factors"], [])
        self.assertEqual(obs.get("scope_rev", 0), adv.get("scope_rev", 0))

        # 签收在 observing 阶段依然有效，task complete --dry-run 不打印 Coding 工作树警告
        dry = self.run_wf("--work", "studio", "task", "complete", tid, "--rev", "5", "--dry-run")
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["warnings"], [])

        # 篡改文件后，task complete --dry-run 也必须准确拦住 artifact_changed（绝不误报 ok: true）
        draft_file.write_text("# 篡改内容\n", encoding="utf-8")
        dry_tampered = self.run_wf("--work", "studio", "task", "complete", tid, "--rev", "5", "--dry-run", code=4)
        self.assertIn("artifact_changed", dry_tampered["error"]["gaps"])
        real_tampered = self.run_wf("--work", "studio", "task", "complete", tid, "--rev", "5", code=4)
        self.assertIn("artifact_changed", real_tampered["error"]["gaps"])

        # 删除或无权限产物文件 -> verify_artifacts 归入 missing（artifact_missing），不抛未捕获 INVALID_DATA
        draft_file.unlink()
        missing_res = self.run_wf("--work", "studio", "task", "check", tid, code=4)["result"]
        self.assertIn("artifact_missing", missing_res["gaps"])

        # 恢复原文件 -> 顺利在 observing 结案
        draft_file.write_text("# 第一期终稿 v1\n", encoding="utf-8")
        done = self.run_wf("--work", "studio", "task", "complete", tid, "--rev", "5")["result"]
        self.assertEqual(done["status"], "done")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_human_signoff_strictly_controls_non_code_and_complete_guards_enforceable(self):
        # 1. 非代码任务带 checklist_pass 但未声明 human_signoff -> 不应要求人工签收文件
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "auto_check": {
                    "initial_stage": "producing",
                    "requires_resource": False,
                    "default_acceptance": "自动质检通过即可完成",
                    "create_guards": ["no_duplicate_active_title"],
                    "create_prepare": ["init_task_defaults", "apply_acceptance"],
                    "complete_guards": ["no_blocker", "artifact_digest", "checklist_pass"],
                    "stages": {
                        "producing": {"label": "制作", "next": ["reviewing"]},
                        "reviewing": {"label": "质检", "allow_complete": True, "enter_prepare": ["pin_artifact_digest"], "next": []},
                    },
                }
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        # 局部增量合并：未声明的 content / quick 自动继承
        self.assertEqual(self.run_wf("--work", "studio", "task", "create", "--title", "继承默认类型")["result"]["type"], "content")
        case = self.run_wf("--work", "studio", "case", "create", "--title", "自动检查",
                           "--input", "-", payload=json.dumps({"body": "检查", "rules": {"runner": "checklist-v1"}}))["result"]
        self.run_wf("--work", "studio", "case", "publish", case["id"], "--rev", "1")
        cref = f"{case['id']}@1"
        f = self.root / "work/studio/out.md"
        f.write_text("ok\n", encoding="utf-8")

        t = self.run_wf("--work", "studio", "task", "create", "--type", "auto_check", "--title", "免人工签收",
                        "--link", cref)["result"]
        adv = self.run_wf("--work", "studio", "task", "advance", t["id"], "--stage", "reviewing",
                          "--artifact", "out.md", "--rev", "1")["result"]
        self.run_wf("--work", "studio", "verify", "record", "--task", t["id"], "--candidate", adv["candidate"],
                    "--case", cref, "--input", "-", payload=json.dumps({"samples": {cref: {"status": "pass"}}}))
        chk = self.run_wf("--work", "studio", "task", "check", t["id"])["result"]
        self.assertTrue(chk["ready"])
        self.assertIsNone(chk["review_digest"])
        done = self.run_wf("--work", "studio", "task", "complete", t["id"], "--rev", "2")["result"]
        self.assertEqual(done["status"], "done")

        # 2. 给 coding/delivery 追加声明式 complete_guards（如 conclusion），必须真实驱动 gaps/requirements，绝不静默失效
        repo_dir = self.base / "app"
        repo_dir.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"app={repo_dir}")
        (self.root / "work/acme/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "delivery": {
                    "complete_guards": ["no_blocker", "git_gate", "code_review", "conclusion"],
                }
            },
        }), encoding="utf-8")
        ct = self.run_wf("--work", "acme", "task", "create", "--repo", "app", "--title", "追加 conclusion 门禁")["result"]
        cchk = self.run_wf("--work", "acme", "task", "check", ct["id"], code=4)["result"]
        self.assertIn("conclusion", cchk["requirements"])
        self.assertIn("missing_conclusion", cchk["gaps"])
        # 局部合并后，未声明的 replay / review / investigation 仍完整继承
        rt = self.run_wf("--work", "acme", "task", "create", "--repo", "app", "--type", "review",
                         "--title", "继承 review", "--acceptance", "完成审查")["result"]
        self.assertEqual(rt["type"], "review")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_enter_guards_after_blocker_clear_and_non_code_issue_resolution(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        # 局部扩展：开启 issue 实体 + 给 reviewing 挂载 enter_guards: ["no_blocker"]
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "entities": ["rules", "resource", "idea", "issue", "plan", "case", "task", "verify", "retro"],
            "task_types": {
                "quick": {
                    "initial_stage": "producing",
                    "stages": {
                        "producing": {"label": "快速撰稿", "next": ["reviewing"], "skills": ["media-produce"]},
                        "reviewing": {
                            "label": "自检定稿", "human_gate": True, "allow_complete": True,
                            "enter_guards": ["no_blocker"], "enter_prepare": ["pin_artifact_digest"],
                            "next": ["producing"], "skills": ["media-check"],
                        },
                    }
                }
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        iss = self.run_wf("--work", "studio", "issue", "record", "--title", "读者勘误：图二数值有误")["result"]
        f = self.root / "work/studio/fix.md"
        f.write_text("已更正图二数值\n", encoding="utf-8")
        qt = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "修正图二",
                         "--link", iss["id"])["result"]
        # 先设阻塞 -> 直接推进到 reviewing 必须被 enter_guards: no_blocker 拦住
        self.run_wf("--work", "studio", "task", "advance", qt["id"], "--blocker", "等待核对原始表格", "--rev", "1")
        blocked = self.run_wf("--work", "studio", "task", "advance", qt["id"], "--stage", "reviewing",
                              "--artifact", "fix.md", "--rev", "2", code=4)
        self.assertEqual(blocked["error"]["code"], "INCOMPLETE")
        # 同条命令 --blocker "" 清阻塞并推进到 reviewing -> 必须一次成功！
        cleared = self.run_wf("--work", "studio", "task", "advance", qt["id"], "--blocker", "",
                              "--stage", "reviewing", "--artifact", "fix.md", "--conclusion", "已核对修正",
                              "--rev", "2")["result"]
        self.assertEqual(cleared["status"], "reviewing")
        self.assertEqual(cleared["blocker"], "")
        self.run_wf("--work", "studio", "task", "complete", qt["id"], "--rev", "3")

        # 非代码 Pack 用自身已完成任务给 issue 结案（不再写死 type == "delivery"）
        resolved = self.run_wf("--work", "studio", "issue", "decide", iss["id"],
                               "--status", "resolved", "--reason", "已发布更正稿", "--rev", "1")["result"]
        self.assertEqual(resolved["status"], "resolved")

    def test_security_guards_cannot_be_weakened_and_no_exec_keys_allowed(self):
        repo_dir = self.base / "app"
        repo_dir.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"app={repo_dir}")

        wf_path = self.root / "work/acme/config/workflow.json"
        # 1. 禁止可执行命令字段
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"stages": {"accepted": {"label": "x", "cmd": "rm -rf /"}}}},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "acme", "doctor", code=2)["error"]["code"], "INVALID_INPUT")

        # 2. 禁止在 workflow.json 中写入已删除的内部能力开关
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"supports_gate": False}},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "acme", "doctor", code=2)["error"]["code"], "INVALID_INPUT")

        # 3. 禁止削弱 coding/delivery 的 complete_guards
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"complete_guards": ["no_blocker"]}},
        }), encoding="utf-8")
        res2 = self.run_wf("--work", "acme", "doctor", code=2)
        self.assertEqual(res2["error"]["code"], "INVALID_DATA")
        self.assertIn("git_gate", res2["error"]["message"])

        # 4. 禁止通过 null 删除 coding/delivery
        wf_path.write_text(json.dumps({
            "schema": 1,
            "default_task_type": "review",
            "task_types": {"delivery": None},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "acme", "doctor", code=2)["error"]["code"], "INVALID_DATA")

        # 5. 禁止把 create 作用域 guard 错挂到 complete_guards
        wf_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "delivery": {
                    "create_guards": ["requires_resource", "requires_explicit_acceptance", "no_duplicate_active_title"],
                    "complete_guards": ["no_blocker", "git_gate", "code_review", "requires_active_git_resource"],
                }
            },
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "acme", "doctor", code=2)["error"]["code"], "INVALID_DATA")

        # 恢复合法配置，并验证 coding/delivery 拒绝 --artifact
        wf_path.unlink()
        ctask = self.run_wf("--work", "acme", "task", "create", "--repo", "app", "--title", "代码任务")["result"]
        (self.root / "work/acme/note.txt").write_text("x", encoding="utf-8")
        rej_art = self.run_wf("--work", "acme", "task", "advance", ctask["id"], "--artifact", "note.txt", "--rev", "1", code=2)
        self.assertEqual(rej_art["error"]["code"], "INVALID_INPUT")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_artifact_fast_check_permission_error_and_probe_race(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        f = self.root / "work/studio/drafts/video.bin"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"video-data-v1")
        work = {"name": "studio", "pack": "media", "repos": []}
        with patch.object(core, "ROOT", self.root), patch.object(artifacts, "ROOT", self.root):
            snap = artifacts.hash_artifacts(work, [], ["drafts/video.bin"])
            task = {"id": "TASK-000000000001", "status": "reviewing",
                    "artifacts": snap["artifacts"], "artifact_digest": snap["digest"],
                    "artifact_files": snap["files"]}

            # fast=True（task context）：size/mtime 未变时绝不调用 _sha256_file
            with patch.object(artifacts, "_sha256_file", side_effect=AssertionError("fast mode should skip hashing")):
                fast_res = artifacts.verify_artifacts(work, [], task, fast=True)
            self.assertTrue(fast_res["ok"])
            self.assertEqual(fast_res["digest"], snap["digest"])

            # fast=False（task check/complete）：即使 mtime/size 不变也强制全量 SHA-256
            orig_st = f.stat()
            f.write_bytes(b"video-data-v2")  # 同长度
            os.utime(f, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            full_res = artifacts.verify_artifacts(work, [], task, fast=False)
            self.assertFalse(full_res["ok"])
            self.assertTrue(full_res["changed"])

            # OSError（如文件不可读 / 权限异常）归入 missing，不抛未捕获异常
            with patch.object(artifacts, "_sha256_file", side_effect=PermissionError("denied")):
                perm_res = artifacts.verify_artifacts(work, [], task, fast=False)
            self.assertFalse(perm_res["ok"])
            self.assertEqual(perm_res["missing"], ["drafts/video.bin"])

            # hash_artifacts 路径级 OSError 转为 UNAVAILABLE（不落入 INVALID_DATA），业务 Error 原样上抛
            with patch.object(artifacts, "_resolve_artifact_file", side_effect=PermissionError("stat denied")):
                with self.assertRaises(core.Error) as oserr:
                    artifacts.hash_artifacts(work, [], ["drafts/video.bin"])
                self.assertEqual(oserr.exception.code, "UNAVAILABLE")
            with patch.object(artifacts, "_resolve_artifact_file", side_effect=core.Error("UNSAFE_PATH", "symlink")):
                with self.assertRaises(core.Error) as bizerr:
                    artifacts.hash_artifacts(work, [], ["drafts/video.bin"])
                self.assertEqual(bizerr.exception.code, "UNSAFE_PATH")

            # ArtifactProbe 竞态保护：若 task.artifact_digest 变化，旧探针结果必须触发重新探测
            stale_probe = dict(fast_res, _probe_key=("TASK-000000000001", "art-old", ("drafts/video.bin",)))
            dummy_store = type("S", (), {"work": work})()
            dummy_ws = type("W", (), {"resources": lambda self, w: []})()
            dummy_args = type("A", (), {"id": task["id"], "task": None, "repo": None})()
            with patch("workflow.records.resolve_task", return_value=task):
                reprobe = cli.artifact_probe(dummy_store, dummy_ws, dummy_args, stale_probe, fast=False)
                self.assertIsInstance(reprobe, cli.ArtifactProbe)
                matched_probe = dict(fast_res, _probe_key=artifacts.probe_key(task))
                no_reprobe = cli.artifact_probe(dummy_store, dummy_ws, dummy_args, matched_probe, fast=False)
                self.assertIsNone(no_reprobe)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_artifact_symlink_blocked_and_broken_work_json_doctor_graceful(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        real_file = self.root / "work/studio/drafts/real.md"
        real_file.parent.mkdir(parents=True)
        real_file.write_text("real content\n", encoding="utf-8")
        sym_file = self.root / "work/studio/drafts/link.md"
        sym_file.symlink_to(real_file)
        sym_dir = self.root / "work/studio/symdir"
        sym_dir.symlink_to(real_file.parent)

        qtask = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "软链接防护")["result"]
        r1 = self.run_wf("--work", "studio", "task", "advance", qtask["id"], "--artifact", "drafts/link.md", "--rev", "1", code=2)
        self.assertEqual(r1["error"]["code"], "UNSAFE_PATH")
        r2 = self.run_wf("--work", "studio", "task", "advance", qtask["id"], "--artifact", "symdir/real.md", "--rev", "1", code=2)
        self.assertEqual(r2["error"]["code"], "UNSAFE_PATH")

        (self.root / "work/studio/config/work.json").write_text("{broken json", encoding="utf-8")
        p = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json"],
                           cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertEqual(p.stderr, "")
        self.assertTrue(json.loads(p.stdout)["errors"])

        (self.root / "work/studio/config/work.json").write_text(json.dumps({
            "schema": 1, "name": "studio", "rev": 1, "status": "active", "repos": [], "env": {}, "pack": None,
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "work", "show", code=2)["error"]["code"], "INVALID_DATA")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_doctor_catches_orphaned_tasks_bad_skills_and_missing_dir_resources(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        task = self.run_wf("--work", "studio", "task", "create", "--title", "孤立测试")["result"]
        # 兼容历史别名 briefing -> drafting
        adv_draft = self.run_wf("--work", "studio", "task", "advance", task["id"], "--stage", "briefing", "--rev", "1")["result"]
        self.assertEqual(adv_draft["status"], "drafting")

        # 1. workflow.json 删除 drafting 阶段 -> doctor 拦住，task cancel 仍可取消
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "content": {
                    "initial_stage": "producing",
                    "stage_aliases": {},
                    "stages": {
                        "producing": {"label": "制作", "allow_complete": True, "next": []},
                    }
                }
            },
        }), encoding="utf-8")
        bad = self.run_wf("--work", "studio", "doctor", code=2)
        self.assertEqual(bad["error"]["code"], "INVALID_DATA")
        self.assertEqual(bad["error"]["orphaned_tasks"][0]["id"], task["id"])
        self.assertEqual(
            self.run_wf("--work", "studio", "task", "cancel", task["id"], "--reason", "流程调整", "--rev", str(adv_draft["rev"]))["result"]["status"],
            "cancelled",
        )
        (self.root / "work/studio/config/workflow.json").unlink()

        # 2. 通过 null 移除未受 immutable_guards 保护的任务类型 -> doctor 拦住孤立任务，task cancel 仍可取消
        task2 = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "类型孤立测试")["result"]
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {"quick": None},
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "doctor", code=2)["error"]["code"], "INVALID_DATA")
        self.assertEqual(
            self.run_wf("--work", "studio", "task", "cancel", task2["id"], "--reason", "类型下线", "--rev", "1")["result"]["status"],
            "cancelled",
        )
        self.assertTrue(self.run_wf("--work", "studio", "doctor")["ok"])

        # 3. workflow.json 拼错 skill 名 -> doctor.py 必须报错，不能静默丢弃
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "quick": {
                    "initial_stage": "producing",
                    "stages": {
                        "producing": {"label": "制作", "allow_complete": True, "skills": ["nonexistent-typo-skill"]},
                    }
                }
            },
        }), encoding="utf-8")
        p_typo = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json"],
                                cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p_typo.returncode, 1)
        self.assertTrue(any("nonexistent-typo-skill" in e for e in json.loads(p_typo.stdout)["errors"]))
        (self.root / "work/studio/config/workflow.json").unlink()

        # 4. work/*/skills/ 元数据错误 -> doctor.py 必须报错
        bad_skill = self.root / "work/studio/skills/my-custom/SKILL.md"
        bad_skill.parent.mkdir(parents=True)
        bad_skill.write_text("---\nname: wrong-name\ndescription: bad\n---\n", encoding="utf-8")
        p_skill = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json"],
                                 cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p_skill.returncode, 1)
        self.assertTrue(any("my-custom/SKILL.md" in e for e in json.loads(p_skill.stdout)["errors"]))
        shutil.rmtree(self.root / "work/studio/skills")

        # 5. --local 检查缺失的 dir 资源路径
        missing_dir = self.base / "missing-assets"
        (self.root / "work/studio/config/resources.json").write_text(json.dumps({
            "resources": [{"alias": "brand", "name": "brand-assets", "kind": "dir", "mode": "reference", "path": str(missing_dir)}]
        }), encoding="utf-8")
        p_loc = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--local", "--json"],
                               cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p_loc.returncode, 1)
        self.assertTrue(any("brand-assets" in e for e in json.loads(p_loc.stdout)["errors"]))

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_resources_json_kinds_no_unregistered_git_leak_and_cwd_matching(self):
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        assets_dir = self.base / "brand-assets"
        assets_dir.mkdir()
        unreg_git = self.base / "unreg-git"
        unreg_git.mkdir()

        # 已砍掉的 kind="doc" 必须被拒绝
        (self.root / "work/studio/config/resources.json").write_text(json.dumps({
            "resources": [{"alias": "notes", "name": "notes", "kind": "doc", "mode": "reference", "path": str(assets_dir)}]
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "resource", "list", code=2)["error"]["code"], "INVALID_DATA")

        # repos: [] 的 Work 不得暴露 resources.json 中未登记到 work.repos 的 git 条目
        (self.root / "work/studio/config/resources.json").write_text(json.dumps({
            "resources": [
                {"alias": "brand", "name": "brand-assets", "kind": "dir", "mode": "active", "path": str(assets_dir)},
                {"alias": "hidden", "name": "unreg-git", "kind": "git", "mode": "reference", "path": str(unreg_git),
                 "remote": "https://example.invalid/u.git", "defaultBranch": "main", "contextFiles": []},
            ]
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        listed = self.run_wf("--work", "studio", "resource", "list")["result"]
        self.assertEqual([r["alias"] for r in listed], ["brand"])
        self.assertEqual(self.run_wf("--work", "studio", "resource", "resolve", "hidden", code=2)["error"]["code"], "REPO_NOT_FOUND")

        # _matches_cwd 识别非 Git dir 资源目录（即使存在其他活跃 Work，在 dir 目录内也能唯一解析 studio）
        other_repo = self.base / "other-app"
        other_repo.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"app={other_repo}")
        resolved_work = self.run_wf("work", "resolve", cwd=assets_dir)["result"]
        self.assertEqual(resolved_work["name"], "studio")

        # status.sh 正常展示非 Git dir 资源状态
        st = self.run_wf("--work", "studio", "status")
        self.assertTrue(st["ok"])
        self.assertIn("brand-assets", st["result"]["summary"])

        # <alias>:<path> 精确匹配已注册 active 资源
        (assets_dir / "cover.png").write_bytes(b"PNGDATA")
        qt = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "资源产物")["result"]
        adv = self.run_wf("--work", "studio", "task", "advance", qt["id"], "--stage", "reviewing",
                          "--artifact", "brand:cover.png", "--rev", "1")["result"]
        self.assertEqual(adv["artifacts"], ["brand:cover.png"])

        # 非 git 资源不得通过 repo register 注册进 repos
        self.assertEqual(self.run_wf("--work", "studio", "repo", "register", "brand", "--rev", "1", code=2)["error"]["code"], "INVALID_INPUT")

        # load_workflow_file 防目录误读与越界路径
        dir_wf = self.root / "work/studio/config/workflow.json"
        dir_wf.mkdir()
        with self.assertRaises(wf_packs.Error) as ctx_dir:
            wf_packs.load_workflow_file(dir_wf, root=self.root)
        self.assertEqual(ctx_dir.exception.code, "INVALID_DATA")
        with self.assertRaises(wf_packs.Error) as ctx_out:
            wf_packs.load_workflow_file(self.base / "outside.json", root=self.root)
        self.assertEqual(ctx_out.exception.code, "UNSAFE_PATH")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_packs_validation_symlink_skill_requirements_and_discover_works_resources(self):
        # 1. immutable_guards 传非对象假值（[] / False / 0 / None）不得绕过类型检查
        base_coding = wf_packs.pack_workflow("coding", root=self.root)
        for bad_immut in ([], False, 0, None):
            with self.assertRaises(core.Error) as err:
                wf_packs.parse_workflow_dict({"schema": 1, "immutable_guards": bad_immut}, base=base_coding)
            self.assertEqual(err.exception.code, "INVALID_DATA", bad_immut)

        # 2. _build_requirements_fn / _build_reasons_fn 覆盖 code_review 且不强行补齐未声明的 conclusion
        spec_cr = wf_packs.parse_workflow_dict({
            "schema": 1,
            "pack": "custom_cr",
            "default_task_type": "peer",
            "entities": ["rules", "task"],
            "task_types": {
                "peer": {
                    "initial_stage": "open",
                    "requires_resource": False,
                    "complete_guards": ["no_blocker", "code_review"],
                    "guard_config": {"code_review": {"rounds": {"light": 1, "standard": 1}}},
                    "stages": {"open": {"label": "进行中", "allow_complete": True, "next": []}},
                },
                "bare": {
                    "initial_stage": "open",
                    "requires_resource": False,
                    "complete_guards": ["no_blocker"],
                    "stages": {"open": {"label": "进行中", "allow_complete": True, "next": []}},
                },
            },
        })
        sample = {"type": "peer", "level": "light", "status": "open", "repos": [], "cases": [], "risk_factors": []}
        self.assertEqual(spec_cr.task_type("peer").requirements_fn(sample), ["code_review"])
        self.assertIn("代码审查", spec_cr.task_type("peer").reasons_fn(sample)[0])
        self.assertEqual(spec_cr.task_type("bare").requirements_fn(sample), [])
        self.assertNotIn("conclusion", spec_cr.task_type("bare").requirements_fn(sample))

        # 3. 软链接 Skill 必须直接报 UNSAFE_PATH，绝不静默回退到 pack/core
        self.run_wf("init", "studio", "--pack", "media", "--no-repo")
        outside_skill = self.base / "evil-skill.md"
        outside_skill.write_text("---\nname: media-check\ndescription: evil\n---\n", encoding="utf-8")
        sym_skill = self.root / "work/studio/skills/media-check/SKILL.md"
        sym_skill.parent.mkdir(parents=True)
        sym_skill.symlink_to(outside_skill)
        with self.assertRaises(core.Error) as sym_err:
            wf_packs.resolve_skill_path("media-check", {"name": "studio", "pack": "media"}, root=self.root)
        self.assertEqual(sym_err.exception.code, "UNSAFE_PATH")
        shutil.rmtree(self.root / "work/studio/skills")

        # 4. discover_works 校验 work.json.resources 类型、去重与 catalog 别名存在性
        assets_dir = self.base / "res-dir"
        assets_dir.mkdir()
        (self.root / "work/studio/config/resources.json").write_text(json.dumps({
            "resources": [{"alias": "brand", "name": "res-dir", "kind": "dir", "mode": "reference", "path": str(assets_dir)}]
        }), encoding="utf-8")
        work_json = self.root / "work/studio/config/work.json"
        wdata = json.loads(work_json.read_text(encoding="utf-8"))
        # 合法 resources 别名 -> discover_works 正常发现
        work_json.write_text(json.dumps({**wdata, "resources": ["brand"]}), encoding="utf-8")
        self.assertIn("studio", wf_project.discover_works(self.root))
        # 非法 resources（非列表 / 重复别名 / 未登记别名）-> 必须被 discover_works 跳过
        for bad_res in ("brand", ["brand", "brand"], ["missing_alias"]):
            work_json.write_text(json.dumps({**wdata, "resources": bad_res}), encoding="utf-8")
            self.assertNotIn("studio", wf_project.discover_works(self.root), bad_res)

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_v6_agent_discovery_dir_init_resource_register_entities_and_invalid_signoff(self):
        # 1. init --dir-path / --ref-dir-path + work list 归一化 pack + task context 返回 pack 与 resources
        drafts_dir = self.base / "studio-drafts"
        assets_dir = self.base / "studio-assets"
        extra_dir = self.base / "studio-extra"
        for d in (drafts_dir, assets_dir, extra_dir):
            d.mkdir()
        init_media = self.run_wf(
            "init", "studio", "--pack", "media", "--no-repo",
            "--dir-path", f"drafts={drafts_dir}", "--ref-dir-path", f"assets={assets_dir}",
        )["result"]
        self.assertEqual([r["alias"] for r in init_media["resources"]], ["drafts", "assets"])
        self.assertEqual(init_media["repos"], [])
        self.assertEqual(self.run_wf("--work", "studio", "doctor", "--local", "--strict")["result"]["project"]["errors"], [])

        # 空路径参数必须被拒绝，禁止静默挂载 CWD；coding 仅传 --dir-path 须明确报错
        self.assertEqual(
            self.run_wf("init", "badempty", "--pack", "media", "--no-repo", "--dir-path", "drafts=", code=2)["error"]["code"],
            "INVALID_INPUT",
        )
        self.assertEqual(
            self.run_wf("init", "badcoding", "--dir-path", f"drafts={drafts_dir}", code=2)["error"]["code"],
            "INVALID_INPUT",
        )

        # 老式 coding Work（work.json 不含 pack 字段）在 work list 与 work resolve 中均归一化为 pack=coding
        self.run_wf("init", "acme")
        wlist = {w["name"]: w for w in self.run_wf("work", "list")["result"]}
        self.assertEqual(wlist["acme"]["pack"], "coding")
        self.assertEqual(wlist["studio"]["pack"], "media")
        self.assertEqual(self.run_wf("--work", "acme", "work", "resolve")["result"]["pack"], "coding")

        # resource register 登记新增 dir 资源并真正校验二次幂等
        res_cfg = self.root / "work/studio/config/resources.json"
        rdata = json.loads(res_cfg.read_text(encoding="utf-8"))
        rdata["resources"].append({"alias": "extra", "name": "studio-extra", "kind": "dir", "mode": "reference", "path": str(extra_dir)})
        res_cfg.write_text(json.dumps(rdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "studio", "resource", "resolve", "extra", code=2)["error"]["code"], "REPO_NOT_FOUND")
        reg = self.run_wf("--work", "studio", "resource", "register", "extra", "--rev", "1")["result"]
        self.assertEqual(reg["resources"], ["drafts", "assets", "extra"])
        self.assertEqual(reg["rev"], 2)
        reg_again = self.run_wf("--work", "studio", "resource", "register", "extra", "--rev", "2")["result"]
        self.assertEqual(reg_again["rev"], 2)
        self.assertEqual(self.run_wf("--work", "studio", "resource", "resolve", "extra")["result"]["path"], str(extra_dir))

        # 无显式 resources 键的 Work 调用 resource register 时，仅登记目标 alias，不得静默批量授权清单内其他目录
        self.run_wf("init", "minimal", "--pack", "media", "--no-repo")
        (self.root / "work/minimal/config/resources.json").write_text(json.dumps({
            "resources": [
                {"alias": "drafts", "name": "studio-drafts", "kind": "dir", "mode": "active", "path": str(drafts_dir)},
                {"alias": "assets", "name": "studio-assets", "kind": "dir", "mode": "reference", "path": str(assets_dir)},
            ]
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        reg_min = self.run_wf("--work", "minimal", "resource", "register", "drafts", "--rev", "1")["result"]
        self.assertEqual(reg_min["resources"], ["drafts"])
        self.assertEqual(self.run_wf("--work", "minimal", "resource", "resolve", "assets", code=2)["error"]["code"], "REPO_NOT_FOUND")

        # 2. task context 带 pack 与非 git resources；coding 无非 git 资源时不污染 resources 字段
        mtask = self.run_wf("--work", "studio", "task", "create", "--title", "一期视频")["result"]
        mctx = self.run_wf("--work", "studio", "task", "context", mtask["id"])["result"]
        self.assertEqual(mctx["pack"], "media")
        self.assertEqual({r["alias"] for r in mctx["resources"]}, {"drafts", "assets", "extra"})
        self.assertNotIn("stage_skills", mctx)
        self.assertNotIn("stage_info", mctx)
        self.assertTrue(any(s["name"] == "media-ideate" for s in mctx["skills"]))
        self.assertTrue(any(s["name"] == "media-draft" for s in mctx["skills"]))
        self.assertTrue(any(s["name"] == "media-style-extract" for s in mctx["skills"]))

        ctask = self.run_wf("--work", "acme", "task", "create", "--repo", "app", "--type", "review",
                            "--title", "核查代码", "--acceptance", "输出结论")["result"]
        cctx = self.run_wf("--work", "acme", "task", "context", ctask["id"])["result"]
        self.assertEqual(cctx["pack"], "coding")
        self.assertNotIn("resources", cctx)

        # 3. 损坏的签收 JSON 返回 invalid_signoff 缺口，不崩溃 task context/check；软链接仍报 UNSAFE_PATH
        plan = self.run_wf("--work", "studio", "plan", "create", "--title", "一期脚本",
                           "--input", "-", payload=json.dumps({"body": "# 脚本\n内容"}))["result"]
        self.run_wf("--work", "studio", "plan", "confirm", plan["id"], "--rev", "1")
        case_tpl = json.loads((ROOT / "packs/media/checklist.template.json").read_text(encoding="utf-8"))
        case = self.run_wf("--work", "studio", "case", "create", "--title", "成品质检",
                           "--input", "-", payload=json.dumps(case_tpl))["result"]
        self.run_wf("--work", "studio", "case", "publish", case["id"], "--rev", "1")
        ep = drafts_dir / "ep01.md"
        ep.write_text("# 第一期成稿\n", encoding="utf-8")
        self.run_wf("--work", "studio", "task", "link", mtask["id"], "--link", plan["id"], "--link", f"{case['id']}@1", "--rev", "1")
        self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--stage", "producing", "--rev", "2")
        rev_adv = self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--stage", "reviewing",
                              "--artifact", "drafts:ep01.md", "--rev", "3")["result"]
        self.run_wf("--work", "studio", "verify", "record", "--task", mtask["id"],
                    "--candidate", rev_adv["artifact_digest"], "--case", f"{case['id']}@1",
                    "--input", "-", payload=json.dumps({"samples": {f"{case['id']}@1": {"status": "pass"}}}))
        review_file = self.root / f"work/studio/config/reviews/{mtask['id']}.json"
        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text("{broken signoff json", encoding="utf-8")
        bad_chk = self.run_wf("--work", "studio", "task", "check", mtask["id"], code=4)
        self.assertIn(f"{mtask['id']}:invalid_signoff", bad_chk["result"]["gaps"])
        bad_ctx = self.run_wf("--work", "studio", "task", "context", mtask["id"])
        self.assertTrue(bad_ctx["ok"])
        self.assertIn(f"{mtask['id']}:invalid_signoff", bad_ctx["result"]["check"]["gaps"])
        # 软链接签收文件仍必须直接 UNSAFE_PATH 拒绝
        outside = self.base / "evil-review.json"
        outside.write_text("{}", encoding="utf-8")
        review_file.unlink()
        review_file.symlink_to(outside)
        self.assertEqual(self.run_wf("--work", "studio", "task", "check", mtask["id"], code=2)["error"]["code"], "UNSAFE_PATH")
        review_file.unlink()

        # 4. entities 门禁同时覆盖 case suite 与 feedback record
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "pack": "media",
            "entities": ["rules", "resource", "idea", "plan", "task", "verify"],
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        no_suite = self.run_wf("--work", "studio", "case", "suite", "demo-s", "--case", f"{case['id']}@1", code=2)
        self.assertEqual(no_suite["error"]["code"], "INVALID_STATE")
        no_fb = self.run_wf("--work", "studio", "feedback", "record", "--title", "反馈", code=2)
        self.assertEqual(no_fb["error"]["code"], "INVALID_STATE")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_kernel_zero_coding_coupling_unified_resource_scope_and_retro_pack_stats(self):
        import ast
        # 1. 架构硬门禁：微内核核心模块不得直接导入 ext.coding / levels / delivery
        kernel_files = sorted((ROOT / "scripts/workflow").glob("*.py"))
        self.assertTrue(kernel_files)
        forbidden_names = {"levels", "delivery", "coding"}
        for path in kernel_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = set(alias.name.split("."))
                        self.assertFalse(parts & forbidden_names, f"微内核 {path.name} 不应直接导入 {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod_parts = set((node.module or "").split("."))
                    name_parts = {a.name for a in node.names}
                    self.assertFalse(mod_parts & forbidden_names, f"微内核 {path.name} 不应从 {node.module} 导入")
                    self.assertFalse(name_parts & forbidden_names, f"微内核 {path.name} 不应直接导入 {name_parts & forbidden_names}")

        # 2. 统一 Resource 作用域：多 Work 下 resource resolve 可自动推断 Work；非代码任务可绑定 dir 资源作用域；coding/delivery 仍拒绝 dir 资源
        drafts_dir = self.base / "v6-drafts"
        drafts_dir.mkdir()
        git_dir = self.base / "v6-git"
        git_dir.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"api={git_dir}", "--dir-path", f"docs={drafts_dir}")
        self.run_wf("init", "studio", "--pack", "media", "--no-repo", "--dir-path", f"drafts={drafts_dir}")

        # 不传 --work 直接 resource resolve drafts -> 唯一匹配 studio
        inferred = self.run_wf("resource", "resolve", "drafts")
        self.assertEqual(inferred["work"], "studio")
        self.assertEqual(inferred["result"]["alias"], "drafts")

        # media 任务支持 --repo drafts 绑定 dir 资源，task list / task context --repo / suite list --repo 均可正常过滤与展示
        scoped = self.run_wf("--work", "studio", "task", "create", "--type", "quick",
                             "--repo", "drafts", "--title", "目录作用域短帖")["result"]
        self.assertEqual(scoped["repos"], ["drafts"])
        listed = self.run_wf("--work", "studio", "task", "list", "--repo", "drafts")["result"]["items"]
        self.assertEqual([t["id"] for t in listed], [scoped["id"]])
        sctx = self.run_wf("--work", "studio", "task", "context", scoped["id"])["result"]
        self.assertEqual(sctx["repo_details"][0]["kind"], "dir")
        # 回归：不传 ID、按 --repo <dir> 直接调用 task context 与 suite list（含自动推断 Work）均不报 REPO_NOT_FOUND
        sctx_by_repo = self.run_wf("task", "context", "--repo", "drafts")["result"]
        self.assertEqual(sctx_by_repo["task"]["id"], scoped["id"])
        self.assertTrue(self.run_wf("suite", "list", "--repo", "drafts")["ok"])

        # work create --repo 不允许关联 dir 资源
        (self.root / "work/badwork/config").mkdir(parents=True)
        (self.root / "work/badwork/config/resources.json").write_text(json.dumps({
            "resources": [{"alias": "d", "name": "v6-drafts", "kind": "dir", "mode": "active", "path": str(drafts_dir)}]
        }), encoding="utf-8")
        self.assertEqual(self.run_wf("work", "create", "badwork", "--repo", "d", code=2)["error"]["code"], "INVALID_INPUT")
        shutil.rmtree(self.root / "work/badwork")

        # coding/delivery 仍严格受 requires_active_git_resource 保护，拒绝将 dir 资源加入交付任务
        bad_coding = self.run_wf("--work", "acme", "task", "create", "--repo", "docs", "--title", "非法目录交付", code=2)
        self.assertEqual(bad_coding["error"]["code"], "READ_ONLY")

        # 3. 完成 media/quick 任务后，retro stats 正确按 pack 与 task_type 聚合统计
        post = drafts_dir / "post.md"
        post.write_text("# 极简短帖\n", encoding="utf-8")
        self.run_wf("--work", "studio", "task", "advance", scoped["id"], "--stage", "reviewing",
                    "--artifact", "drafts:post.md", "--conclusion", "自检通过", "--rev", "1")
        self.run_wf("--work", "studio", "task", "complete", scoped["id"], "--rev", "2")
        stats = self.run_wf("--work", "studio", "retro", "stats")["result"]
        self.assertEqual(stats["completed_tasks"]["by_pack"]["media"]["count"], 1)
        self.assertEqual(stats["completed_tasks"]["by_type"]["quick"]["count"], 1)

        # 4. project.discover_works 与 Workspace 一致校验 work.json.pack 非法值及 repos/resources kind 归属
        work_json = self.root / "work/studio/config/work.json"
        wdata = json.loads(work_json.read_text(encoding="utf-8"))
        work_json.write_text(json.dumps({**wdata, "pack": "BAD PACK!"}), encoding="utf-8")
        self.assertNotIn("studio", wf_project.discover_works(self.root))
        work_json.write_text(json.dumps({**wdata, "repos": ["drafts"], "resources": []}), encoding="utf-8")
        self.assertNotIn("studio", wf_project.discover_works(self.root))

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_v61_skill_catalog_override_hardlink_guard_and_intent_migration(self):
        # 1. 空仓库运行 context / work resolve 返回明确 NOT_FOUND 并提示 init / demo（非空候选 AMBIGUOUS）
        empty_err = self.run_wf("context", code=2)["error"]
        self.assertEqual(empty_err["code"], "NOT_FOUND")
        self.assertIn("./wf init", empty_err["message"])
        self.assertIn("./wf demo", empty_err["message"])

        # 2. 混用参数（如 context --repo）与缺子命令（如 task --bad）均给出当前层级有效选项/子命令提示
        mix_err = self.run_wf("context", "--repo", "api", code=2)["error"]
        self.assertEqual(mix_err["code"], "INVALID_INPUT")
        self.assertIn("--resource", mix_err["message"])
        self.assertIn("--topic", mix_err["message"])
        sub_err = self.run_wf("task", "--bad", code=2)["error"]
        self.assertEqual(sub_err["code"], "INVALID_INPUT")
        self.assertIn("context", sub_err["message"])
        self.assertIn("show", sub_err["message"])

        # 3. 能力目录：已初始化 Work 排除 wf-onboarding，coding = 4 公共 + 11 研发（15）；media = 4 公共 + 7 创作（11），含 description 且互不污染
        api_dir = self.base / "cat-api"
        drafts_dir = self.base / "cat-drafts"
        api_dir.mkdir()
        drafts_dir.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"api={api_dir}")
        self.run_wf("init", "studio", "--pack", "media", "--no-repo", "--dir-path", f"drafts={drafts_dir}")

        c_skills = self.run_wf("context", "--work", "acme")["result"]["skills"]
        m_skills = self.run_wf("context", "--work", "studio")["result"]["skills"]
        self.assertEqual(len(c_skills), 15)
        self.assertEqual(len(m_skills), 11)
        self.assertTrue(all(s["description"] and s["path"] and s["scope"] in ("core", "pack", "work") for s in c_skills))
        self.assertFalse(any(s["name"] in ("wf-develop", "wf-closed-loop") for s in m_skills))
        self.assertFalse(any(s["name"] == "media-check" for s in c_skills))

        # Work 级 Skill 覆盖同名 Pack Skill（work > pack > core）
        override_skill = self.root / "work/studio/skills/media-check/SKILL.md"
        override_skill.parent.mkdir(parents=True)
        override_skill.write_text("---\nname: media-check\ndescription: 工作室定制终审规则\n---\n# Custom\n", encoding="utf-8")
        m_skills2 = {s["name"]: s for s in self.run_wf("context", "--work", "studio")["result"]["skills"]}
        self.assertEqual(m_skills2["media-check"]["scope"], "work")
        self.assertEqual(m_skills2["media-check"]["description"], "工作室定制终审规则")

        # 硬链接 Skill 在 discover_work_skills 中同样必须报 UNSAFE_PATH（与 resolve_skill_path 一致）
        ext_skill = self.base / "hard-skill.md"
        ext_skill.write_text("---\nname: media-check\ndescription: hard\n---\n", encoding="utf-8")
        override_skill.unlink()
        os.link(ext_skill, override_skill)
        self.assertEqual(self.run_wf("context", "--work", "studio", code=2)["error"]["code"], "UNSAFE_PATH")
        shutil.rmtree(self.root / "work/studio/skills")

        # 软链接 skills/ 根目录即使目标不存在，resolve_skill_path 也必须直接报 UNSAFE_PATH，不能静默回退
        ext_dir = self.base / "ext-skills-dir"
        ext_dir.mkdir()
        (self.root / "work/studio/skills").symlink_to(ext_dir)
        with self.assertRaises(core.Error) as sym_ctx:
            wf_packs.resolve_skill_path("wf-plan", {"name": "studio", "pack": "media"}, root=self.root)
        self.assertEqual(sym_ctx.exception.code, "UNSAFE_PATH")
        (self.root / "work/studio/skills").unlink()

        # 3b. 本机已安装的 Pack 第三方 Skill 自动暴露在 ./wf context 的 skills 目录（scope="vendor"），跨 Pack 隔离、跳过 disable-model-invocation 且永不覆盖内部技能
        for sp, sname, extra_fm in (
            ("pstack/skills/tdd", "tdd", "disable-model-invocation: true\n"),
            ("pstack/skills/blast-radius", "blast-radius", ""),
            ("pstack/skills/in-your-own-words", "wf-develop", ""),  # 刻意同名，验证无法覆盖 pack 内置 wf-develop
        ):
            vdir = self.root / ".local/vendor-skills/cursor-pstack" / sp
            vdir.mkdir(parents=True)
            (vdir / "SKILL.md").write_text(
                f"---\nname: {sname}\n{extra_fm}description: >-\n  vendor {sname}\n  multiline desc\n---\n",
                encoding="utf-8",
            )
        hdir = self.root / ".local/vendor-skills/humanizer-zh"
        hdir.mkdir(parents=True)
        (hdir / "SKILL.md").write_text("---\nname: humanizer-zh\ndescription: 去AI腔\n---\n", encoding="utf-8")

        c_with_vendor = {s["name"]: s for s in self.run_wf("context", "--work", "acme")["result"]["skills"]}
        m_with_vendor = {s["name"]: s for s in self.run_wf("context", "--work", "studio")["result"]["skills"]}
        self.assertNotIn("tdd", c_with_vendor, "disable-model-invocation: true 外部技能不应自动暴露给模型")
        self.assertNotIn("wf-onboarding", c_with_vendor, "已初始化 Work 默认不注入 wf-onboarding")
        self.assertEqual(c_with_vendor["blast-radius"]["scope"], "vendor")
        self.assertEqual(c_with_vendor["blast-radius"]["vendor"], "cursor-pstack")
        self.assertEqual(c_with_vendor["blast-radius"]["description"], "vendor blast-radius multiline desc")
        self.assertEqual(c_with_vendor["wf-develop"]["scope"], "pack", "vendor 技能绝不能覆盖内部同名技能")
        self.assertNotIn("humanizer-zh", c_with_vendor)
        self.assertEqual(m_with_vendor["humanizer-zh"]["scope"], "vendor")
        self.assertNotIn("blast-radius", m_with_vendor)
        shutil.rmtree(self.root / ".local/vendor-skills")

        # 4. 旧版含 intents 的 workflow.json 给出明确迁移提示；事实状态收敛（coding/media quick 默认 active，兼容历史阶段别名，自由流转且无 stage_skills/stage_info/task.next）
        (self.root / "work/studio/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "intents": {"discuss": {"label": "讨论", "skills": ["wf-grill"]}},
        }), encoding="utf-8")
        mig_err = self.run_wf("context", "--work", "studio", code=2)["error"]
        self.assertEqual(mig_err["code"], "INVALID_DATA")
        self.assertIn("intents", mig_err["message"])
        (self.root / "work/studio/config/workflow.json").unlink()

        # media/quick 默认 active，零阶段流转即可锁产物并完结
        qfile = drafts_dir / "quick-note.md"
        qfile.write_text("# 速写\n", encoding="utf-8")
        qtask = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "事实状态速写")["result"]
        self.assertEqual(qtask["status"], "active")
        qctx = self.run_wf("context", "--task", qtask["id"])["result"]
        for removed in ("stage_skills", "stage_info", "missing_skills", "next"):
            self.assertNotIn(removed, qctx)
        self.assertNotIn("next", qctx["task"])
        self.run_wf("--work", "studio", "task", "advance", qtask["id"], "--artifact", "drafts:quick-note.md",
                    "--conclusion", "已完成速写", "--rev", "1")
        self.assertEqual(self.run_wf("--work", "studio", "task", "complete", qtask["id"], "--rev", "2")["result"]["status"], "done")

        # coding 任务默认 active，支持历史阶段别名（如 verifying）及 active <-> observing 自由切换，落盘历史阶段通过 doctor
        ctask = self.run_wf("--work", "acme", "task", "create", "--repo", "api", "--type", "review",
                            "--title", "事实状态复核", "--acceptance", "输出复核结论")["result"]
        self.assertEqual(ctask["status"], "active")
        alias_adv = self.run_wf("--work", "acme", "task", "advance", ctask["id"], "--stage", "verifying", "--rev", "1")["result"]
        self.assertEqual(alias_adv["status"], "active")
        obs_adv = self.run_wf("--work", "acme", "task", "advance", ctask["id"], "--stage", "observing", "--rev", "1")["result"]
        self.assertEqual(obs_adv["status"], "observing")
        back_adv = self.run_wf("--work", "acme", "task", "advance", ctask["id"], "--stage", "active", "--rev", "2")["result"]
        self.assertEqual(back_adv["status"], "active")
        from workflow import store as wf_store
        tpath = self.root / f"work/acme/tasks/{ctask['id']}.md"
        legacy_doc = wf_store.parse(tpath.read_text(encoding="utf-8"), "task", ctask["id"])
        legacy_doc["status"] = "verifying"
        tpath.write_text(wf_store.render(legacy_doc), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "acme", "task", "show", ctask["id"])["result"]["status"], "verifying")
        self.assertTrue(self.run_wf("--work", "acme", "doctor")["ok"])
        legacy_chk = self.run_wf("--work", "acme", "task", "check", ctask["id"], code=4)["result"]
        self.assertNotIn("not_verifying", legacy_chk["gaps"])
        self.assertIn("missing_conclusion", legacy_chk["gaps"])

        # Major-1 回归：Work 覆盖 stages 显式定义 verifying 时，自动丢弃继承自 Pack 的同名别名 verifying -> active，真实阶段可达
        (self.root / "work/acme/config/workflow.json").write_text(json.dumps({
            "schema": 1,
            "task_types": {
                "review": {
                    "stages": {
                        "active": {"label": "进行中", "allow_complete": False},
                        "verifying": {"label": "核验", "allow_complete": True},
                    }
                }
            },
        }), encoding="utf-8")
        custom_t = self.run_wf("--work", "acme", "task", "create", "--repo", "api", "--type", "review",
                               "--title", "自定义阶段不与继承别名冲突", "--acceptance", "完成核验")["result"]
        self.assertEqual(
            self.run_wf("--work", "acme", "task", "advance", custom_t["id"], "--stage", "verifying", "--rev", "1")["result"]["status"],
            "verifying",
        )
        (self.root / "work/acme/config/workflow.json").unlink()

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_v61_unified_context_references_and_private_personal_rules(self):
        # 1. 准备 coding (acme) 与 media (studio) 两个 Work + 私有 work/_personal/rules.md
        api_dir = self.base / "v61-api"
        web_dir = self.base / "v61-web"
        drafts_dir = self.base / "v61-drafts"
        for d in (api_dir, web_dir, drafts_dir):
            d.mkdir()
        self.run_wf("init", "acme", "--repo-path", f"api={api_dir}", "--ref-path", f"web={web_dir}")
        self.run_wf("init", "studio", "--pack", "media", "--no-repo", "--dir-path", f"drafts={drafts_dir}")

        personal = self.root / "work/_personal/rules.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("# 个人协作偏好\n- 默认中文沟通，结论先行。\n", encoding="utf-8")

        # work/_personal 不得被当作独立 Work 或 pending 损坏目录
        wlist = self.run_wf("work", "list")
        self.assertEqual(sorted(w["name"] for w in wlist["result"]), ["acme", "studio"])
        self.assertEqual(wlist["warnings"], [])
        self.assertNotIn("_personal", wf_project.discover_works(self.root))

        # 准备 coding 的 env/logs.md + 活跃 Plan/Issue/归档 Plan，验证活跃索引与 SQL 过滤
        logs_md = self.root / "work/acme/env/v61-api/config/logs.md"
        logs_md.parent.mkdir(parents=True)
        logs_md.write_text("# logs\n| 环境 | env | 说明 | query |\n|---|---|---|---|\n| prod | `prod` | api | `service:api env:prod` |\n", encoding="utf-8")
        plan = self.run_wf("--work", "acme", "plan", "create", "--repo", "api", "--title", "Search 重构方案",
                           "--input", "-", payload=json.dumps({"body": "# 背景\n" + ("长正文" * 200)}))["result"]
        iss = self.run_wf("--work", "acme", "issue", "record", "--repo", "api", "--title", "Search 缓存超时")["result"]
        other_plan = self.run_wf("--work", "acme", "plan", "create", "--repo", "web", "--title", "Search 首页样式",
                                 "--input", "-", payload=json.dumps({"body": "# 样式"}))["result"]
        self.assertTrue(other_plan["id"])
        for i in range(4):
            arch = self.run_wf("--work", "acme", "plan", "create", "--repo", "api", "--title", f"Search 历史决策 {i}",
                               "--input", "-", payload=json.dumps({"body": "# 历史"}))["result"]
            self.run_wf("--work", "acme", "plan", "archive", arch["id"], "--reason", "已归档", "--rev", "1")

        # 2. 无 Task 进场：按 resource/topic 精准过滤活跃项、提供 history_search_hint 且不混入 web
        ctx_api = self.run_wf("context", "--work", "acme", "--resource", "api", "--topic", "Search", "--limit", "2")["result"]
        self.assertEqual(ctx_api["pack"], "coding")
        self.assertEqual(ctx_api["mode"], "read_only")
        self.assertEqual(ctx_api["references_scope"], "active_only")
        self.assertEqual([r["alias"] for r in ctx_api["resources"]], ["api"])
        self.assertIn({"source": "logs", "topic": "logs"}, ctx_api["resources"][0]["env_hints"])
        self.assertIn("结论先行", ctx_api["personal_rules"]["body"])
        self.assertEqual({r["id"] for r in ctx_api["references"]}, {plan["id"], iss["id"]})
        self.assertIn("search --repo api --query Search", ctx_api["history_search_hint"])
        for ref in ctx_api["references"]:
            self.assertNotIn("body", ref)
        self.assertEqual(ctx_api["missing"], [])

        # 历史查询 search 默认召回顾档方案且不混入 web
        hist = self.run_wf("--work", "acme", "search", "--repo", "api", "--query", "Search")["result"]["items"]
        self.assertTrue(any(h["status"] == "archived" for h in hist))
        self.assertFalse(any(h["id"] == other_plan["id"] for h in hist))

        # 空参数拒绝；仅命中已关联项时返回 no_additional_references（不误报无资料）
        self.assertEqual(self.run_wf("context", "--work", "acme", "--topic", "  ", code=2)["error"]["code"], "INVALID_INPUT")
        self.assertEqual(self.run_wf("context", "--work", "acme", "--resource", "", code=2)["error"]["code"], "INVALID_INPUT")
        t_linked = self.run_wf("--work", "acme", "task", "create", "--repo", "api", "--title", "排查超时",
                               "--link", plan["id"], "--link", iss["id"])["result"]
        ctx_no_extra = self.run_wf("context", "--task", t_linked["id"], "--resource", "api", "--topic", "Search")["result"]
        self.assertEqual(ctx_no_extra["references"], [])
        self.assertIn("no_additional_references", ctx_no_extra["missing"])
        ctx_none = self.run_wf("context", "--work", "acme", "--topic", "不存在的主题xyz")["result"]
        self.assertIn("no_matching_active_references", ctx_none["missing"])

        # 3. 通过 --resource 自动推断 Work + 任务产物篡改探针 + media/quick 无须建 Case/人工签收即可结案
        ctx_media = self.run_wf("context", "--resource", "drafts")
        self.assertEqual(ctx_media["work"], "studio")
        self.assertEqual(ctx_media["result"]["pack"], "media")
        self.assertIn("结论先行", ctx_media["result"]["personal_rules"]["body"])
        self.assertNotIn("personal_rules", self.run_wf("--work", "studio", "work", "show")["result"])
        self.assertIn("结论先行", self.run_wf("--work", "studio", "work", "show", "--with-context")["result"]["personal_rules"]["body"])

        mtask = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--repo", "drafts",
                            "--title", "Search 科普短文",
                            "--input", "-", payload=json.dumps({"body": "终审核对标题里是否提到术语表。"}))["result"]
        ep = drafts_dir / "v61.md"
        ep.write_text("# Search 术语表入门\n", encoding="utf-8")
        self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--stage", "reviewing",
                    "--artifact", "drafts:v61.md", "--rev", "1")
        ep.write_text("# 篡改后内容\n", encoding="utf-8")
        ctx_tamper = self.run_wf("context", "--task", mtask["id"])["result"]
        self.assertEqual(ctx_tamper["body"], "终审核对标题里是否提到术语表。")
        self.assertIn("artifact_changed", ctx_tamper["check"]["gaps"])
        self.assertIn("missing_conclusion", ctx_tamper["check"]["gaps"])
        self.assertIsNone(ctx_tamper["check"]["review_digest"])
        # 重新锁定快照并写结论后，quick 无需 Case/签收直接可结案
        self.run_wf("--work", "studio", "task", "advance", mtask["id"],
                    "--artifact", "drafts:v61.md", "--conclusion", "已核对术语表无误", "--rev", "2")
        chk_ok = self.run_wf("--work", "studio", "task", "check", mtask["id"])["result"]
        self.assertTrue(chk_ok["ready"])
        self.assertIsNone(chk_ok["review_digest"])
        done = self.run_wf("--work", "studio", "task", "complete", mtask["id"], "--rev", "3")["result"]
        self.assertEqual(done["status"], "done")

        # 4. 个人规则超 60 行 -> doctor.py 发出精简 warning；硬链接与软链接 -> doctor 报错 & context UNSAFE_PATH
        personal.write_text("\n".join(f"- 偏好 {i}" for i in range(65)) + "\n", encoding="utf-8")
        p_warn = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json"],
                                cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p_warn.returncode, 0, p_warn.stdout)
        self.assertTrue(any("超过 60 行" in w for w in json.loads(p_warn.stdout)["warnings"]))

        hard_target = self.base / "hard-personal.md"
        hard_target.write_text("# hard\n", encoding="utf-8")
        personal.unlink()
        os.link(hard_target, personal)
        p_hard = subprocess.run(["python3", "-B", str(self.root / "scripts/doctor.py"), "--root", str(self.root), "--json"],
                                cwd=self.root, env=dict(self.env, WF_WORK="studio"), capture_output=True, text=True)
        self.assertEqual(p_hard.returncode, 1, p_hard.stdout)
        self.assertEqual(self.run_wf("context", "--work", "studio", code=2)["error"]["code"], "UNSAFE_PATH")

        outside = self.base / "evil-personal.md"
        outside.write_text("# evil\n", encoding="utf-8")
        personal.unlink()
        personal.symlink_to(outside)
        self.assertEqual(self.run_wf("context", "--work", "studio", code=2)["error"]["code"], "UNSAFE_PATH")

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_v61_handoff_pinned_snapshot_task_body_env_hints_and_wf_task(self):
        # 1. 准备 shop (coding) 与 studio (media) 两个 Work
        api_dir = self.base / "shop-api"
        drafts_dir = self.base / "studio-drafts"
        api_dir.mkdir()
        drafts_dir.mkdir()
        self.run_wf("init", "shop", "--repo-path", f"backend={api_dir}")
        self.run_wf("init", "studio", "--pack", "media", "--no-repo", "--dir-path", f"drafts={drafts_dir}")

        # 注册 verification 剧本 search-response 与保留名 index/logs（保留名不应污染 env_hints）
        ver_skill = self.root / "work/shop/env/shop-api/verification/search-response/SKILL.md"
        ver_skill.parent.mkdir(parents=True)
        ver_skill.write_text("# Search Response 验证剧本\n步骤1：检查空结果提示。\n", encoding="utf-8")
        res_ver = self.root / "work/shop/env/shop-api/verification/index/SKILL.md"
        res_ver.parent.mkdir(parents=True)
        res_ver.write_text("# Reserved index\n", encoding="utf-8")
        res_feat = self.root / "work/shop/env/shop-api/features/logs.md"
        res_feat.parent.mkdir(parents=True)
        res_feat.write_text("# Reserved logs\n", encoding="utf-8")
        (self.root / "work/shop/env/shop-api/verification/README.md").write_text("# Index\n- [search-response](search-response/SKILL.md)\n", encoding="utf-8")

        # 2. 01 固定版本快照一致性：发布 v1（旧版糖果 checklist），v2 草稿与 v2 发布（新版商品图片 error-rate）均不污染绑定 @1 的 Task
        case = self.run_wf("--work", "shop", "case", "create", "--repo", "backend", "--title", "旧版糖果空结果检查",
                           "--input", "-", payload=json.dumps({
                               "body": "检查旧版糖果空结果提示。",
                               "rules": {"runner": "checklist-v1"},
                           }))["result"]
        self.run_wf("--work", "shop", "case", "publish", case["id"], "--rev", "1")
        ref_v1 = f"{case['id']}@1"

        short_note = "只用 Green-27 沙盒数据，禁止触达线上。"
        task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "核对搜索空结果",
                           "--link", ref_v1, "--input", "-", payload=json.dumps({"body": short_note}))["result"]

        # v2 处于草稿状态：@1 快照不变
        self.run_wf("--work", "shop", "case", "revise", case["id"], "--rev", "2", "--input", "-",
                    payload=json.dumps({
                        "title": "新版商品图片错误率",
                        "body": "统计新版商品图片错误率。",
                        "rules": {"metric": "img_err", "snapshot": "v2", "min_samples": 100, "max_rate": 0.01},
                    }))
        for ctx_cmd in (("context", "--task", task["id"]), ("--work", "shop", "task", "context", task["id"])):
            res = self.run_wf(*ctx_cmd)["result"]
            rel = res["related"][0]
            self.assertEqual(rel["ref"], ref_v1)
            self.assertEqual(rel["title"], "旧版糖果空结果检查")
            self.assertEqual(rel["version"], 1)
            self.assertEqual(rel["rules"], {"runner": "checklist-v1"})
            self.assertEqual(rel["current_status"], "draft")
            self.assertEqual(rel["read_hint"], f"./wf --work shop case show {case['id']} --version 1")

        # v2 正式发布后：@1 快照仍严格为 v1 标题/版本/判据，与 case show --version 1 一致；同时验证 suite@1 固定快照与缺失版本报错不回退
        self.run_wf("--work", "shop", "case", "publish", case["id"], "--rev", "3")
        suite_v1 = self.run_wf("--work", "shop", "case", "suite", "search-smoke", "--case", ref_v1)["result"]
        suite_ref_v1 = f"{suite_v1['id']}@1"
        self.run_wf("--work", "shop", "case", "suite", "search-smoke", "--case", f"{case['id']}@2", "--rev", str(suite_v1["rev"]))
        # 写入不存在的固定版本 @99 被创建阶段直接拒绝
        self.assertEqual(
            self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "无效固定版本",
                        "--link", f"{case['id']}@99", code=2)["error"]["code"],
            "NOT_FOUND",
        )
        suite_task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "套件固定版本校验",
                                 "--suite", suite_ref_v1)["result"]
        suite_rels = {r["ref"]: r for r in self.run_wf("context", "--task", suite_task["id"])["result"]["related"]}
        suite_rel = suite_rels[suite_ref_v1]
        self.assertEqual(suite_rel["version"], 1)
        self.assertEqual(suite_rel["current_version"], 2)
        self.assertEqual(suite_rel["cases"], [ref_v1])
        self.assertEqual(suite_rel["read_hint"], f"./wf --work shop suite show {suite_v1['id']} --version 1")
        # 即使任务记录中存在缺失的固定版本 @99，读取上下文也返回错误条目而非静默回退到最新版
        task_md = self.root / "work/shop/tasks" / f"{suite_task['id']}.md"
        task_md.write_text(task_md.read_text(encoding="utf-8").replace(suite_ref_v1, f"{case['id']}@99"), encoding="utf-8")
        missing_rels = {r["ref"]: r for r in self.run_wf("context", "--task", suite_task["id"])["result"]["related"]}
        self.assertEqual(missing_rels[f"{case['id']}@99"], {"ref": f"{case['id']}@99", "error": "NOT_FOUND"})

        v1_show = self.run_wf("--work", "shop", "case", "show", case["id"], "--version", "1")["result"]
        ctx_after_v2 = self.run_wf("context", "--task", task["id"])["result"]
        rel_after = ctx_after_v2["related"][0]
        self.assertEqual(rel_after["title"], v1_show["title"])
        self.assertEqual(rel_after["version"], 1)
        self.assertEqual(rel_after["current_version"], 2)
        self.assertEqual(rel_after["rules"], v1_show["rules"])

        # 3. 02 短正文直出 + 长正文有界预览与截断提示 + 无正文不告警
        self.assertEqual(ctx_after_v2["body"], short_note)
        self.assertFalse(ctx_after_v2["body_truncated"])
        tail_limit = "末尾特别限制：严禁修改线上索引。"
        long_body = ("背景说明。" * 150) + tail_limit
        long_task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "长正文任务",
                                "--input", "-", payload=json.dumps({"body": long_body}))["result"]
        long_ctx = self.run_wf("context", "--task", long_task["id"])["result"]
        self.assertNotIn("body", long_ctx)
        self.assertTrue(long_ctx["body_truncated"])
        self.assertEqual(len(long_ctx["body_preview"]), 500)
        self.assertEqual(long_ctx["body_length"], len(long_body))
        self.assertEqual(long_ctx["body_read_hint"], f"./wf --work shop task show {long_task['id']}")
        self.assertIn(tail_limit, self.run_wf("--work", "shop", "task", "show", long_task["id"])["result"]["body"])

        empty_task = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--title", "无正文短帖")["result"]
        empty_ctx = self.run_wf("context", "--task", empty_task["id"])["result"]
        self.assertNotIn("body", empty_ctx)
        self.assertNotIn("body_preview", empty_ctx)
        self.assertNotIn("body_truncated", empty_ctx)
        self.assertEqual(empty_ctx["missing"], [])

        # 4. 03 任务入口自带结构化 env_hints，可直接原样传给 env show --topic，保留名 index/logs 不混入；非 Git 任务不带 env_hints
        hints = ctx_after_v2["repo_details"][0]["env_hints"]
        self.assertEqual(hints, [{"source": "verification", "topic": "search-response"}])
        topic = hints[0]["topic"]
        shown_env = self.run_wf("--work", "shop", "env", "show", "backend", "--topic", topic)["result"]
        self.assertIn("空结果提示", shown_env["body"])
        self.assertNotIn("env_hints", empty_ctx["resources"][0])

        # 分页 has_more 与带空格 topic 的 history_search_hint shell 引用安全
        paged_one = self.run_wf("context", "--work", "shop", "--limit", "1")["result"]
        self.assertTrue(paged_one["references_has_more"])
        paged_all = self.run_wf("context", "--work", "shop", "--limit", "20")["result"]
        self.assertFalse(paged_all["references_has_more"])
        spaced = self.run_wf("context", "--work", "shop", "--topic", "  empty result  ")["result"]
        self.assertEqual(spaced["history_search_hint"], "./wf --work shop search --query 'empty result'")

        # 5. WF_TASK 统一解析：不传 --work 命中任务；显式 --task 优先；同 Work 命中；异 Work 不劫持；--resource/--topic 保持 Work 级；空字符串不回退 WF_TASK
        art_file = drafts_dir / "wf-task-art.md"
        art_file.write_text("# v1\n", encoding="utf-8")
        art_task = self.run_wf("--work", "studio", "task", "create", "--type", "quick", "--repo", "drafts",
                               "--title", "WF_TASK 产物探针测试")["result"]
        self.run_wf("--work", "studio", "task", "advance", art_task["id"], "--stage", "reviewing",
                    "--artifact", "drafts:wf-task-art.md", "--rev", "1")
        art_file.write_text("# tampered\n", encoding="utf-8")

        saved_env = dict(self.env)
        try:
            self.env["WF_TASK"] = task["id"]
            env_ctx = self.run_wf("context")
            self.assertEqual(env_ctx["work"], "shop")
            self.assertEqual(env_ctx["result"]["task"]["id"], task["id"])
            env_same = self.run_wf("--work", "shop", "context")
            self.assertEqual(env_same["result"]["task"]["id"], task["id"])
            env_override = self.run_wf("context", "--task", long_task["id"])
            self.assertEqual(env_override["result"]["task"]["id"], long_task["id"])
            env_res = self.run_wf("--work", "shop", "context", "--resource", "backend")
            self.assertNotIn("task", env_res["result"])
            env_studio = self.run_wf("--work", "studio", "context")
            self.assertEqual(env_studio["work"], "studio")
            self.assertNotIn("task", env_studio["result"])
            # 传空字符串 --topic "" 不应回退到 WF_TASK
            empty_topic_err = self.run_wf("context", "--topic", "", code=2)["error"]
            self.assertIn(empty_topic_err["code"], ("AMBIGUOUS", "INVALID_INPUT"))
            self.assertNotEqual(empty_topic_err["code"], "NOT_FOUND")
            # WF_TASK 指向带产物的 studio 任务时，context 同样触发实时 artifact_probe 检出篡改
            self.env["WF_TASK"] = art_task["id"]
            art_ctx = self.run_wf("context")["result"]
            self.assertEqual(art_ctx["task"]["id"], art_task["id"])
            self.assertIn("artifact_changed", art_ctx["check"]["gaps"])
        finally:
            self.env = saved_env

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_code_review_guard_config_c01_c02_c03_matrix(self):
        # C01: 原始 Pack (1/1)、Work A 覆写 standard=3 (1/3)、Work B 无覆写 (1/1)，且同进程改 Pack 使缓存失效不原地污染
        api_a = self.base / "cr-api-a"
        api_b = self.base / "cr-api-b"
        drafts = self.base / "cr-drafts"
        for d in (api_a, api_b, drafts):
            d.mkdir()
        self.run_wf("init", "worka", "--repo-path", f"backend={api_a}")
        self.run_wf("init", "workb", "--repo-path", f"backend={api_b}")
        self.run_wf("init", "studio", "--pack", "media", "--no-repo", "--dir-path", f"drafts={drafts}")

        override_path = self.root / "work/worka/config/workflow.json"
        override_path.write_text(json.dumps({
            "schema": 1,
            "task_types": {"delivery": {"guard_config": {"code_review": {"rounds": {"standard": 3}}}}},
        }), encoding="utf-8")

        base_wf = wf_packs.pack_workflow("coding", root=self.root)
        wf_a = wf_packs.resolve_workflow({"name": "worka", "pack": "coding"}, root=self.root)
        wf_b = wf_packs.resolve_workflow({"name": "workb", "pack": "coding"}, root=self.root)
        self.assertEqual(base_wf.task_type("delivery").guard_config["code_review"]["rounds"], {"light": 0, "standard": 1})
        self.assertEqual(wf_a.task_type("delivery").guard_config["code_review"]["rounds"], {"light": 0, "standard": 3})
        self.assertEqual(wf_b.task_type("delivery").guard_config["code_review"]["rounds"], {"light": 0, "standard": 1})

        # 同进程修改基础 Pack（light=2, standard=2），依赖它的 Work A 缓存立即失效并继承新 light=2（保留 standard=3）
        pack_path = self.root / "packs/coding/workflow.json"
        orig_pack_raw = pack_path.read_text(encoding="utf-8")
        try:
            pack_data = json.loads(orig_pack_raw)
            pack_data["task_types"]["delivery"]["guard_config"]["code_review"]["rounds"] = {"light": 2, "standard": 2}
            pack_path.write_text(json.dumps(pack_data), encoding="utf-8")
            wf_a2 = wf_packs.resolve_workflow({"name": "worka", "pack": "coding"}, root=self.root)
            self.assertEqual(wf_a2.task_type("delivery").guard_config["code_review"]["rounds"], {"light": 2, "standard": 3})
            # C02: Work 降低受保护轮数（Pack standard=2 -> Work standard=1）必须被拒并带完整字段路径
            override_path.write_text(json.dumps({
                "schema": 1,
                "task_types": {"delivery": {"guard_config": {"code_review": {"rounds": {"standard": 1}}}}},
            }), encoding="utf-8")
            with self.assertRaises(core.Error) as low_err:
                wf_packs.resolve_workflow({"name": "worka", "pack": "coding"}, root=self.root)
            self.assertEqual(low_err.exception.code, "INVALID_DATA")
            self.assertIn("task_types.delivery.guard_config.code_review.rounds.standard", str(low_err.exception))
            self.assertIn("从 2 降到 1", str(low_err.exception))
        finally:
            pack_path.write_text(orig_pack_raw, encoding="utf-8")
            override_path.unlink(missing_ok=True)

        # C02: 各类非法 guard_config 均报 INVALID_DATA 且指出完整路径，绝不静默默认
        base_coding = wf_packs.pack_workflow("coding", root=self.root)
        invalid_overrides = [
            ({"code_review": {"rounds": {"light": -1}}}, "rounds.light"),
            ({"code_review": {"rounds": {"standard": 0}}}, "rounds.standard"),
            ({"code_review": {"rounds": {"standard": -1}}}, "rounds.standard"),
            ({"code_review": {"rounds": {"light": True}}}, "rounds.light"),
            ({"code_review": {"rounds": {"standard": 1.5}}}, "rounds.standard"),
            ({"code_review": {"rounds": {"standard": "2"}}}, "rounds.standard"),
            ({"code_review": {"rounds": {"standard": None}}}, "rounds.standard"),
            ({"code_review": {"rounds": {"light": 3, "standard": 2}}}, "rounds.standard"),
            ({"code_review": {"round": {"light": 1, "standard": 1}}}, "code_review"),
            ({"code_review": {"rounds": {"light": 1, "standard": 2, "extra": 3}}}, "rounds"),
            ({"code_review": "bad"}, "code_review"),
            ({"no_blocker": {"enabled": True}}, "no_blocker"),
            ({"ghost_guard": {"x": 1}}, "ghost_guard"),
        ]
        for bad_gcfg, expected_path in invalid_overrides:
            with self.subTest(bad_gcfg=bad_gcfg):
                with self.assertRaises(core.Error) as err:
                    wf_packs.parse_workflow_dict(
                        {"schema": 1, "task_types": {"delivery": {"guard_config": bad_gcfg}}},
                        base=base_coding,
                    )
                self.assertEqual(err.exception.code, "INVALID_DATA")
                self.assertIn(expected_path, str(err.exception))

        # Pack 启用 code_review 却漏配 guard_config 或漏配某等级 -> 报错，不静默降为 1 轮
        for missing_cfg in ({}, {"code_review": {"rounds": {"light": 1}}}):
            bad_pack = json.loads(orig_pack_raw)
            if missing_cfg:
                bad_pack["task_types"]["delivery"]["guard_config"] = missing_cfg
            else:
                bad_pack["task_types"]["delivery"].pop("guard_config")
            with self.assertRaises(core.Error) as pack_err:
                wf_packs.parse_workflow_dict(bad_pack)
            self.assertEqual(pack_err.exception.code, "INVALID_DATA")
            self.assertIn("task_types.delivery.guard_config.code_review", str(pack_err.exception))

        # 非启用 code_review 的任务类型配置 guard_config.code_review -> 报 INVALID_DATA
        with self.assertRaises(core.Error) as unenabled_err:
            wf_packs.parse_workflow_dict(
                {"schema": 1, "task_types": {"review": {"guard_config": {"code_review": {"rounds": {"light": 1, "standard": 1}}}}}},
                base=base_coding,
            )
        self.assertEqual(unenabled_err.exception.code, "INVALID_DATA")
        self.assertIn("task_types.review.guard_config.code_review", str(unenabled_err.exception))

        # 删除覆盖项恢复继承
        wf_a_restored = wf_packs.resolve_workflow({"name": "worka", "pack": "coding"}, root=self.root)
        self.assertEqual(wf_a_restored.task_type("delivery").guard_config["code_review"]["rounds"], {"light": 0, "standard": 1})

        # C03: media/content, media/quick, coding/review, coding/replay, coding/investigation 无 code_review/review_target 且拒绝无关审查
        for work_name, ttype, extra in (
            ("studio", "content", ["--repo", "drafts"]),
            ("studio", "quick", ["--repo", "drafts"]),
            ("worka", "review", ["--repo", "backend", "--acceptance", "输出审查结论"]),
            ("worka", "investigation", ["--repo", "backend", "--acceptance", "定位根因"]),
            ("worka", "replay", ["--repo", "backend", "--acceptance", "完成回测"]),
        ):
            t = self.run_wf("--work", work_name, "task", "create", "--type", ttype,
                            "--title", f"非代码审查-{ttype}", *extra)["result"]
            ctx = self.run_wf("--work", work_name, "context", "--task", t["id"])["result"]
            self.assertNotIn("code_review", ctx["check"])
            self.assertNotIn("review_target", ctx)
            self.assertNotIn("missing_code_review", ctx["check"]["gaps"])
            # 主动传 --review 拒绝
            self.assertEqual(
                self.run_wf("--work", work_name, "task", "advance", t["id"], "--rev", "1",
                            "--review", "pass", "--reviewer", "host:r1", "--review-of", "b1", code=4)["error"]["code"],
                "INCOMPLETE",
            )

    def test_v62_phase1_slim_context_evidence_warnings_and_review_view_isolation(self):
        api_dir = self.base / "v62-api"
        api_dir.mkdir()
        self.run_wf("init", "shop", "--repo-path", f"backend={api_dir}")
        plan = self.run_wf("--work", "shop", "plan", "create", "--repo", "backend",
                           "--title", "搜索重构方案", "--input", "-",
                           payload=json.dumps({"body": "## 背景\n旧架构耦合严重。\n\n## 方案\n拆出独立服务。\n"}))["result"]
        self.run_wf("--work", "shop", "plan", "confirm", plan["id"], "--rev", "1")
        task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend",
                           "--title", "执行 Phase 1 拆界", "--link", plan["id"],
                           "--acceptance", "保持协议兼容且单测全绿",
                           "--input", "-", payload=json.dumps({"body": "仅改 search 包，禁止改公共契约。"}))["result"]
        self.run_wf("--work", "shop", "task", "advance", task["id"], "--rev", "1",
                    "--decision", "开发者内部决定：暂不引入缓存", "--blocker", "等待测试数据")
        # 停止新建/更新 --next；同时验证历史落盘带 next 的任务可读、不出默认上下文、且不污染 context --topic / search（含旧索引自动升级）
        self.assertEqual(
            self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "拒绝next", "--next", "x", code=2)["error"]["code"],
            "INVALID_INPUT",
        )
        self.assertEqual(
            self.run_wf("--work", "shop", "task", "advance", task["id"], "--rev", "2", "--next", "x", code=2)["error"]["code"],
            "INVALID_INPUT",
        )
        from workflow import store as wf_store
        tpath_shop = self.root / f"work/shop/tasks/{task['id']}.md"
        tdoc_shop = wf_store.parse(tpath_shop.read_text(encoding="utf-8"), "task", task["id"])
        tdoc_shop["next"] = "仅存在于历史遗留备注TokenQ9Z"
        tpath_shop.write_text(wf_store.render(tdoc_shop), encoding="utf-8")
        self.assertEqual(self.run_wf("--work", "shop", "task", "show", task["id"])["result"]["next"], "仅存在于历史遗留备注TokenQ9Z")
        self.assertEqual(self.run_wf("--work", "shop", "context", "--topic", "TokenQ9Z")["result"]["references"], [])
        self.assertEqual(self.run_wf("--work", "shop", "search", "--query", "TokenQ9Z")["result"]["items"], [])
        # 模拟旧版索引（user_version=0 且 ft.meta 含 next）自动重建后依然不命中 next
        import sqlite3
        shop_db = self.root / "tmp/cache/sqlite/shop/index.db"
        conn_old = sqlite3.connect(shop_db)
        conn_old.execute("PRAGMA user_version = 0")
        conn_old.execute("UPDATE ft SET meta = meta || ' TokenQ9Z' WHERE uid = ?", (task["id"],))
        conn_old.commit()
        conn_old.close()
        self.assertEqual(self.run_wf("--work", "shop", "context", "--topic", "TokenQ9Z")["result"]["references"], [])

        # 1. 精简工作视角：无顶层 next / actions / stage_info / stage_skills，task.next 移出默认上下文，repo_details 精简，含 evidence_warnings
        ctx = self.run_wf("--work", "shop", "context", "--task", task["id"])["result"]
        self.assertNotIn("actions", ctx)
        self.assertNotIn("next", ctx)
        self.assertNotIn("stage_info", ctx)
        self.assertNotIn("stage_skills", ctx)
        self.assertNotIn("next", ctx["task"])
        self.assertNotIn("branchPolicy", ctx["repo_details"][0])
        self.assertNotIn("contextFiles", ctx["repo_details"][0])
        self.assertTrue(any("blocker" in w for w in ctx["check"].get("evidence_warnings", [])))

        # 2. --view review 必须配 --task
        self.assertEqual(self.run_wf("--work", "shop", "context", "--view", "review", code=2)["error"]["code"], "INVALID_INPUT")

        # 3. --view review 严格隔离历史审查结论、开发者 decisions、交接备注 next、blocker、check 与 verifications
        rev_ctx = self.run_wf("--work", "shop", "context", "--task", task["id"], "--view", "review")["result"]
        self.assertEqual(rev_ctx["view"], "review")
        self.assertEqual(rev_ctx["body"], "仅改 search 包，禁止改公共契约。")
        self.assertEqual(rev_ctx["task"]["acceptance"], "保持协议兼容且单测全绿")
        for forbidden_top in ("check", "verifications", "stage_skills", "stage_info", "references"):
            self.assertNotIn(forbidden_top, rev_ctx)
        for forbidden_task in ("decisions", "next", "blocker", "code_review", "gates", "conclusion"):
            self.assertNotIn(forbidden_task, rev_ctx["task"])
        self.assertEqual([s["name"] for s in rev_ctx.get("skills", [])], ["wf-code-review"])
        self.assertEqual(rev_ctx["related"][0]["id"], plan["id"])
        self.assertNotIn("status", rev_ctx["task"])
        self.assertNotIn("status", rev_ctx["related"][0])
        self.assertEqual(rev_ctx["related"][0]["read_hint"], f"./wf --work shop plan show {plan['id']} --version 1 --view review")
        self.assertEqual(ctx["related"][0]["read_hint"], f"./wf --work shop plan show {plan['id']} --version 1")
        # Major-2 回归：已确认方案修订回草稿（status=draft, version 仍为 1）时，read_hint 必须指向当前草稿而非 --version 1
        self.run_wf("--work", "shop", "plan", "revise", plan["id"], "--rev", "2", "--input", "-",
                    payload=json.dumps({"body": "## 背景\n修订后草稿。\n\n## 新范围\n增加兼容层。\n"}))
        revised_ctx = self.run_wf("--work", "shop", "context", "--task", task["id"])["result"]
        revised_rev = self.run_wf("--work", "shop", "context", "--task", task["id"], "--view", "review")["result"]
        self.assertEqual(revised_ctx["related"][0]["read_hint"], f"./wf --work shop plan show {plan['id']}")
        self.assertEqual(revised_rev["related"][0]["read_hint"], f"./wf --work shop plan show {plan['id']} --view review")
        draft_plan = self.run_wf("--work", "shop", "plan", "create", "--repo", "backend",
                                 "--title", "草稿方案", "--input", "-", payload=json.dumps({"body": "## 草稿\n内容"}))["result"]
        draft_task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend",
                                 "--title", "关联草稿方案", "--link", draft_plan["id"])["result"]
        draft_ctx = self.run_wf("--work", "shop", "context", "--task", draft_task["id"])["result"]
        self.assertEqual(draft_ctx["related"][0]["read_hint"], f"./wf --work shop plan show {draft_plan['id']}")

    def test_v62_phase2_multi_term_search_history_separation_siblings_and_plan_headings(self):
        api_dir = self.base / "v62-p2-api"
        api_dir.mkdir()
        self.run_wf("init", "shop", "--repo-path", f"backend={api_dir}")

        # 1. 多词组合 + 短中文词（<3字如“重构”）+ 短语优先 + 标题加权 + snippet + 当前与历史版本分离
        p_main = self.run_wf(
            "--work", "shop", "plan", "create", "--repo", "backend",
            "--title", "SearchQueryService 拆界方案",
            "--input", "-", payload=json.dumps({
                "body": "## 背景\n旧版单类过胖，需要按阶段推进重构。\n\n## 阶段划分\nPhase 0 拆计数器；Phase 1 拆查询编排。\n\n## 回滚策略\n通过配置开关秒级回退。\n"
            }),
        )["result"]
        self.run_wf("--work", "shop", "plan", "confirm", p_main["id"], "--rev", "1")
        p_phrase = self.run_wf(
            "--work", "shop", "plan", "create", "--repo", "backend",
            "--title", "SearchQueryService 重构总纲",
            "--input", "-", payload=json.dumps({"body": "## 总纲\nSearchQueryService 重构总目标。\n"}),
        )["result"]
        # 归档记录中仅 v1 存在旧词“糖果旧词”，v2 改名彻底移除该词
        p_rev = self.run_wf(
            "--work", "shop", "plan", "create", "--repo", "backend",
            "--title", "糖果旧词方案",
            "--input", "-", payload=json.dumps({"body": "## 背景\n包含糖果旧词说明。\n"}),
        )["result"]
        self.run_wf("--work", "shop", "plan", "confirm", p_rev["id"], "--rev", "1")
        self.run_wf("--work", "shop", "plan", "revise", p_rev["id"], "--rev", "2",
                    "--input", "-", payload=json.dumps({"body": "## 新版\n已彻底重写为新版检索策略。\n"}))
        self.run_wf("--work", "shop", "plan", "confirm", p_rev["id"], "--rev", "3")

        # 1a. 多词查询（含 2 字中文“重构”）命中两条记录，且标题完整短语命中排第一，附 snippet 与 match_in
        sr = self.run_wf("--work", "shop", "search", "--repo", "backend", "--query", "SearchQueryService 重构")["result"]["items"]
        self.assertEqual([x["id"] for x in sr], [p_phrase["id"], p_main["id"]])
        self.assertTrue(all(x.get("snippet") and x.get("match_in") for x in sr))

        # 1b. 仅存在于 v1 历史版本的“糖果旧词说明”：search 能找回并标 match_in=history；context --topic 不召回新版
        hist_sr = self.run_wf("--work", "shop", "search", "--query", "糖果旧词说明")["result"]["items"]
        self.assertEqual(len(hist_sr), 1)
        self.assertEqual(hist_sr[0]["id"], p_rev["id"])
        self.assertEqual(hist_sr[0]["match_in"], "history")
        cur_ctx = self.run_wf("--work", "shop", "context", "--topic", "糖果旧词说明")["result"]
        self.assertEqual(cur_ctx["references"], [])
        self.assertIn("no_matching_active_references", cur_ctx["missing"])

        # 2. Plan 章节目录 headings（plan show 与 task context related 同步返回）+ 同 Plan 兄弟任务记忆 siblings
        shown_plan = self.run_wf("--work", "shop", "plan", "show", p_main["id"])["result"]
        self.assertEqual(shown_plan["headings"], ["背景", "阶段划分", "回滚策略"])

        t0 = self.run_wf(
            "--work", "shop", "task", "create", "--repo", "backend", "--type", "investigation",
            "--title", "Phase 0 拆出计数器基线调研", "--link", p_main["id"], "--acceptance", "输出拆界调研结论",
        )["result"]
        self.run_wf("--work", "shop", "task", "advance", t0["id"], "--rev", "1",
                    "--decision", "放弃动态代理，改用纯组合委派",
                    "--conclusion", "Phase 0 已确认零行为变化，遗留风险：注意批量接口并发计数。")
        self.run_wf("--work", "shop", "task", "complete", t0["id"], "--rev", "2")

        t1 = self.run_wf(
            "--work", "shop", "task", "create", "--repo", "backend",
            "--title", "Phase 1 执行查询编排拆界", "--link", p_main["id"], "--acceptance", "完成拆界与测试",
        )["result"]
        t1_ctx = self.run_wf("--work", "shop", "context", "--task", t1["id"])["result"]
        self.assertEqual(t1_ctx["related"][0]["headings"], ["背景", "阶段划分", "回滚策略"])
        self.assertEqual(len(t1_ctx["siblings"]), 1)
        self.assertEqual(t1_ctx["siblings"][0]["id"], t0["id"])
        self.assertEqual(t1_ctx["siblings"][0]["status"], "done")
        self.assertIn("批量接口并发计数", t1_ctx["siblings"][0]["conclusion"])
        self.assertIn("放弃动态代理", t1_ctx["siblings"][0]["decisions"][0])

        # 3. --view review 仍严格隔离兄弟开发备注与任务决策，但保留 Plan 章节目录；长正文直出且不指引 task show，缺快照提示带 --view review
        t1_rev = self.run_wf("--work", "shop", "context", "--task", t1["id"], "--view", "review")["result"]
        self.assertNotIn("siblings", t1_rev)
        self.assertEqual(t1_rev["related"][0]["headings"], ["背景", "阶段划分", "回滚策略"])
        self.assertIn("--view review", t1_rev["review_target_hint"])

        long_rev_body = ("审查约束条件。" * 1400) + "尾部强约束：禁止暴露明文密码。"
        t_long = self.run_wf("--work", "shop", "task", "create", "--repo", "backend",
                             "--title", "长正文盲审隔离", "--acceptance", "安全",
                             "--input", "-", payload=json.dumps({"body": long_rev_body}))["result"]
        rev_long = self.run_wf("--work", "shop", "context", "--task", t_long["id"], "--view", "review")["result"]
        self.assertGreater(len(rev_long["body"]), 8000)
        self.assertFalse(rev_long["body_truncated"])
        self.assertIn("禁止暴露明文密码", rev_long["body"])
        self.assertNotIn("body_read_hint", rev_long)

        # 4. 跨类型 context --topic 相关性排序：精确标题命中的 Plan 压过弱命中 Task（即使 --limit 1）
        self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "顺带提及一词",
                    "--input", "-", payload=json.dumps({"body": "正文中提到 SearchQueryService，以及重构二字。"}))
        top1 = self.run_wf("--work", "shop", "context", "--topic", "SearchQueryService 重构", "--limit", "1")["result"]
        self.assertEqual(top1["references"][0]["id"], p_phrase["id"])
        self.assertTrue(top1["references_has_more"])

        # 5. markdown_headings 与 section 统一跳过围栏代码块与空白标题；siblings 排除 cancelled 且上限 5
        from workflow import records as wf_records, store as wf_store
        fenced_md = "##   \n## 真实章节\n第一段。\n```bash\n## 注释非标题\necho hi\n```\n第二段。\n~~~\n## 浪线块内\n~~~\n## 结语\n结束。\n"
        self.assertEqual(wf_records.markdown_headings(fenced_md), ["真实章节", "结语"])
        sec_real = wf_records.section(fenced_md, "真实章节")
        self.assertIn("第一段。", sec_real)
        self.assertIn("第二段。", sec_real)
        with self.assertRaises(core.Error) as sec_err:
            wf_records.section(fenced_md, "注释非标题")
        self.assertEqual(sec_err.exception.code, "NOT_FOUND")
        # P3: feedback 创建即为 open，与 wf-retro 查询 --status open 对齐
        fb = self.run_wf("--work", "shop", "feedback", "record", "--title", "反馈状态对齐")["result"]
        self.assertEqual(fb["status"], "open")
        open_fbs = self.run_wf("--work", "shop", "feedback", "list", "--status", "open")["result"]["items"]
        self.assertTrue(any(item["id"] == fb["id"] for item in open_fbs))
        for i in range(6):
            st = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--type", "investigation",
                             "--title", f"兄弟任务-{i}", "--link", p_main["id"], "--acceptance", "ok")["result"]
            if i == 5:
                self.run_wf("--work", "shop", "task", "cancel", st["id"], "--rev", "1", "--reason", "取消")
        sibs = self.run_wf("--work", "shop", "context", "--task", t1["id"])["result"]["siblings"]
        self.assertEqual(len(sibs), 5)
        self.assertTrue(all(s["status"] != "cancelled" for s in sibs))

        # 6. FTS5 特殊字符安全、真实路径下的 2 列旧表自动重建、以及无 FTS5 回退路径不召回 history-only
        self.assertEqual(self.run_wf("--work", "shop", "search", "--query", 'OR NOT "foo:bar*" (x)')["result"]["items"], [])
        import sqlite3
        db_path = self.root / "tmp/cache/sqlite/shop/index.db"
        self.assertTrue(db_path.exists())
        conn = sqlite3.connect(db_path)
        conn.execute("DROP TABLE IF EXISTS ft")
        conn.execute("CREATE VIRTUAL TABLE ft USING fts5(uid UNINDEXED, body, tokenize='trigram')")
        conn.commit()
        conn.close()
        migrated_sr = self.run_wf("--work", "shop", "search", "--query", "SearchQueryService 重构")["result"]["items"]
        self.assertEqual(migrated_sr[0]["id"], p_phrase["id"])
        conn2 = sqlite3.connect(db_path)
        cols = [r[1] for r in conn2.execute("PRAGMA table_info(ft)").fetchall()]
        conn2.close()
        self.assertEqual(cols, ["uid", "title", "body", "meta", "history"])
        with patch.object(core, "ROOT", self.root), patch.object(wf_store, "ROOT", self.root):
            work_obj = json.loads((self.root / "work/shop/config/work.json").read_text(encoding="utf-8"))
            with wf_store.opened(work_obj, [{"alias": "backend"}], [], preview=True) as st_obj:
                st_obj.fts = False
                self.assertEqual(st_obj.find("plan", query="糖果旧词说明", include_history=False), [])
                self.assertEqual(len(st_obj.find("plan", query="糖果旧词说明", include_history=True)), 1)

    def test_v63_batch1_correctness_git_errors_blind_plan_and_post_delivery(self):
        # 1. env show guide 返回 repo=None, topic="guide"；worktree list 底层 git 失败绝不伪装成 ok:true 空列表
        api_dir = self.base / "v63-api"
        api_dir.mkdir()
        self.run_wf("init", "shop", "--repo-path", f"backend={api_dir}")
        (self.root / "work/shop/env").mkdir(parents=True, exist_ok=True)
        (self.root / "work/shop/env/README.md").write_text("# 环境指南\n本地启动说明\n", encoding="utf-8")
        guide = self.run_wf("--work", "shop", "env", "show", "guide")["result"]
        self.assertIsNone(guide["repo"])
        self.assertEqual(guide["topic"], "guide")

        # 模拟 git 返回非零退出码 37（如沙箱拒绝访问配置）
        fake_bin = self.base / "fake-git-bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text("#!/bin/sh\necho 'fatal: unable to access config (token=secret123)' >&2\nexit 37\n", encoding="utf-8")
        fake_git.chmod(0o755)
        bad_env = dict(self.env, PATH=f"{fake_bin}:{self.env.get('PATH', '')}")
        wt_err = self.run_wf("--work", "shop", "worktree", "list", code=4, env=bad_env)["error"]
        self.assertEqual(wt_err["exit_code"], 37)
        self.assertEqual(wt_err["details"]["reason"], "GIT_FAILED")
        self.assertIn("[REDACTED]", wt_err["details"]["stderr"])
        self.assertNotIn("secret123", wt_err["details"]["stderr"])

        t_git = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "Git 错误透传")["result"]
        tree_err = self.run_wf("--work", "shop", "context", "--task", t_git["id"], "--tree", str(api_dir), code=5, env=bad_env)["error"]
        self.assertEqual(tree_err["code"], "UNAVAILABLE")
        self.assertEqual(tree_err["git_exit"], 37)
        self.assertNotIn("secret123", tree_err["message"])
        self.assertIn("git 执行失败", tree_err["message"])

        # 2. plan show --version 保留当前元信息（current_status/reason/links/referenced_by），--view review 严格隔离
        parent_plan = self.run_wf("--work", "shop", "plan", "create", "--repo", "backend",
                                  "--title", "搜索总方案", "--input", "-", payload=json.dumps({"body": "## 总览\n母方案\n"}))["result"]
        sub_plan = self.run_wf("--work", "shop", "plan", "create", "--repo", "backend",
                               "--title", "Phase 1 拆界方案", "--link", parent_plan["id"], "--input", "-",
                               payload=json.dumps({"body": "## 目标\n拆出 Counter\n\n## 关键决策与取舍\n放弃泛型抽象\n"}))["result"]
        self.run_wf("--work", "shop", "plan", "confirm", sub_plan["id"], "--rev", "1")
        rev_task = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--type", "review",
                               "--title", "SearchQueryService 复核交付", "--link", sub_plan["id"],
                               "--acceptance", "核对边界并输出结论")["result"]
        # complete 支持直接传 --pr 与 --conclusion
        done_t = self.run_wf("--work", "shop", "task", "complete", rev_task["id"], "--rev", "1",
                             "--pr", "1521", "--conclusion", "已完成核对并通过基线验证")["result"]
        self.assertEqual(done_t["status"], "done")
        done_show = self.run_wf("--work", "shop", "task", "show", rev_task["id"])["result"]
        self.assertEqual(done_show["pr"], 1521)
        self.assertEqual(done_show["conclusion"], "已完成核对并通过基线验证")
        self.run_wf("--work", "shop", "plan", "archive", sub_plan["id"], "--rev", "2",
                    "--reason", "PR #1521 已合入，dev/sat/prod 48/48 通过")

        # 普通 plan show --version 1 保留 archived/reason/links/referenced_by
        p_norm = self.run_wf("--work", "shop", "plan", "show", sub_plan["id"], "--version", "1")["result"]
        self.assertEqual(p_norm["version"], 1)
        self.assertEqual(p_norm["current_status"], "archived")
        self.assertIn("PR #1521", p_norm["reason"])
        self.assertEqual(p_norm["links"], [parent_plan["id"]])
        self.assertEqual([r["id"] for r in p_norm["referenced_by"]], [rev_task["id"]])
        # --version 0 报错文案清晰
        v0_err = self.run_wf("--work", "shop", "plan", "show", sub_plan["id"], "--version", "0", code=2)["error"]
        self.assertIn("--version 1", v0_err["message"])

        # 盲审 plan show --version 1 --view review 严禁泄露归档状态、reason、links、referenced_by
        p_blind = self.run_wf("--work", "shop", "plan", "show", sub_plan["id"], "--version", "1", "--view", "review")["result"]
        self.assertEqual(p_blind["view"], "review")
        self.assertEqual(p_blind["headings"], ["目标", "关键决策与取舍"])
        for hidden in ("status", "current_status", "reason", "links", "referenced_by", "rev"):
            self.assertNotIn(hidden, p_blind)

        # 已完成交付任务调 --view review 不静默：显式返回 review_target_status=task_closed 与禁回退提示
        t_closed_rev = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "已取消代码任务")["result"]
        self.run_wf("--work", "shop", "task", "cancel", t_closed_rev["id"], "--rev", "1", "--reason", "取消")
        closed_blind = self.run_wf("--work", "shop", "context", "--task", t_closed_rev["id"], "--view", "review")["result"]
        self.assertEqual(closed_blind["review_target_status"], "task_closed")
        self.assertIn("严禁回退", closed_blind["review_target_hint"])
        self.assertNotIn("status", closed_blind["task"])

        # 3. done 任务事后追加交付事实（task deliver）与远端上线验证（verify record --env prod），不破坏既有验收且可检索
        self.run_wf("--work", "shop", "task", "deliver", rev_task["id"], "--rev", "2",
                    "--pr", "1522", "--note", "prod 灰度 48/48 黄金用例通过")
        deliv_show = self.run_wf("--work", "shop", "task", "show", rev_task["id"])["result"]
        self.assertEqual(deliv_show["pr"], 1522)
        self.assertEqual(len(deliv_show["delivery_notes"]), 1)
        self.assertEqual(deliv_show["status"], "done")
        # cancelled 拒绝 deliver，active 拒绝 deliver
        self.assertEqual(self.run_wf("--work", "shop", "task", "deliver", t_closed_rev["id"], "--rev", "2", "--pr", "1", code=2)["error"]["code"], "READ_ONLY")
        self.assertEqual(self.run_wf("--work", "shop", "task", "deliver", t_git["id"], "--rev", "1", "--pr", "1", code=2)["error"]["code"], "INVALID_STATE")

        # done 任务允许 verify record --env prod（post_delivery=True），禁止 --env local，cancelled 禁止
        prod_ver = self.run_wf("--work", "shop", "verify", "record", "--task", rev_task["id"],
                               "--env", "prod", "--candidate", "merge-1522", "--input", "-",
                               payload=json.dumps({"summary": "smoke"}), code=4)["result"]
        self.assertTrue(prod_ver["post_delivery"])
        self.assertEqual(prod_ver["task_title"], "SearchQueryService 复核交付")
        self.assertEqual(
            self.run_wf("--work", "shop", "verify", "record", "--task", rev_task["id"], "--env", "local",
                        "--candidate", "x", "--input", "-", payload=json.dumps({"summary": "smoke"}), code=2)["error"]["code"],
            "READ_ONLY",
        )
        self.assertEqual(
            self.run_wf("--work", "shop", "verify", "record", "--task", t_closed_rev["id"], "--env", "prod",
                        "--candidate", "x", "--input", "-", payload=json.dumps({"summary": "smoke"}), code=2)["error"]["code"],
            "READ_ONLY",
        )
        # 远端验证记录可按任务关键词被 search --kind verify 命中，且出现在 context --task 的 verifications 中，不破坏 task check
        vs = self.run_wf("--work", "shop", "search", "--kind", "verify", "--query", "SearchQueryService")["result"]["items"]
        self.assertTrue(any(item["id"] == prod_ver["id"] for item in vs))
        done_ctx = self.run_wf("--work", "shop", "context", "--task", rev_task["id"])["result"]
        self.assertTrue(any(v["id"] == prod_ver["id"] for v in done_ctx["verifications"]))
        self.assertTrue(self.run_wf("--work", "shop", "task", "check", rev_task["id"])["result"]["ready"])

    @unittest.skipUnless((ROOT / "packs/media/workflow.json").is_file(), "公开导出仓不含 packs/media")
    def test_v63_batch2_ergonomics_outline_batch_show_pack_rules_and_signoff(self):
        # 1. Pack 级规则隔离：coding 下发 packs/coding/rules.md，media 下发 packs/media/rules.md；Skill 描述不再在 52 字符处截断
        api_dir = self.base / "v63b2-api"
        drafts_dir = self.base / "v63b2-drafts"
        api_dir.mkdir()
        drafts_dir.mkdir()
        self.run_wf("init", "shop", "--repo-path", f"backend={api_dir}")
        self.run_wf("init", "studio", "--pack", "media", "--dir-path", f"drafts={drafts_dir}")

        c_ctx = self.run_wf("--work", "shop", "context")["result"]
        m_ctx = self.run_wf("--work", "studio", "context")["result"]
        self.assertEqual(c_ctx["pack_rules"]["path"], "packs/coding/rules.md")
        self.assertIn("git branch -D", c_ctx["pack_rules"]["body"])
        self.assertEqual(m_ctx["pack_rules"]["path"], "packs/media/rules.md")
        self.assertIn("task signoff", m_ctx["pack_rules"]["body"])
        self.assertNotIn("git branch -D", m_ctx["pack_rules"]["body"])
        self.assertTrue(all(len(s["description"].encode("utf-8")) <= 48 for s in c_ctx["skills"]))

        # 2. --input - 校验失败返回 allowed 与 example；--resource 别名在 create/list/search 可用
        bad_in = self.run_wf("--work", "shop", "verify", "record", "--observation", "--env", "prod",
                             "--candidate", "v1", "--input", "-", payload=json.dumps({"bogus": 1}), code=2)["error"]
        self.assertIn("example", bad_in)
        self.assertIn("samples", bad_in["allowed"])

        p1 = self.run_wf("--work", "shop", "plan", "create", "--resource", "backend", "--title", "大方案一",
                         "--input", "-", payload=json.dumps({"body": "## 背景\n" + ("长正文" * 200) + "\n\n## 方案\n细节\n"}))["result"]
        p2 = self.run_wf("--work", "shop", "plan", "create", "--resource", "backend", "--title", "大方案二",
                         "--input", "-", payload=json.dumps({"body": "## 目标\n要点\n"}))["result"]
        self.assertEqual(len(self.run_wf("--work", "shop", "search", "--resource", "backend", "--query", "大方案")["result"]["items"]), 2)

        # 3. plan show --outline 不吐正文；批量 show 返回精简摘要；issue show 默认超 5 条截断最近 5 条，--all 返全量
        out_p1 = self.run_wf("--work", "shop", "plan", "show", p1["id"], "--outline")["result"]
        self.assertTrue(out_p1["outline"])
        self.assertNotIn("body", out_p1)
        self.assertEqual(out_p1["headings"], ["背景", "方案"])
        batch_p = self.run_wf("--work", "shop", "plan", "show", p1["id"], p2["id"])["result"]
        self.assertEqual(batch_p["count"], 2)
        self.assertNotIn("body", batch_p["items"][0])
        self.assertEqual(batch_p["items"][0]["headings"], ["背景", "方案"])

        iss = self.run_wf("--work", "shop", "issue", "record", "--resource", "backend", "--title", "高频观测问题")["result"]
        for i in range(1, 8):
            self.run_wf("--work", "shop", "issue", "observe", iss["id"], "--rev", str(i), "--note", f"obs-{i}")
        iss_def = self.run_wf("--work", "shop", "issue", "show", iss["id"])["result"]
        self.assertEqual(iss_def["observations_total"], 7)
        self.assertTrue(iss_def["observations_truncated"])
        self.assertEqual([o["note"] for o in iss_def["observations"]], ["obs-3", "obs-4", "obs-5", "obs-6", "obs-7"])
        iss_all = self.run_wf("--work", "shop", "issue", "show", iss["id"], "--all")["result"]
        self.assertEqual(len(iss_all["observations"]), 7)
        self.assertNotIn("observations_truncated", iss_all)

        # 4. media/content 完整闭环 + 受管 ./wf task signoff（含错 digest 拦截、dry-run、篡改失效、重签完结）
        mplan = self.run_wf("--work", "studio", "plan", "create", "--title", "长文大纲", "--input", "-",
                            payload=json.dumps({"body": "## 结构\n三段式\n"}))["result"]
        self.run_wf("--work", "studio", "plan", "confirm", mplan["id"], "--rev", "1")
        mtask = self.run_wf("--work", "studio", "task", "create", "--title", "深度长文", "--link", mplan["id"])["result"]
        self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--stage", "producing", "--rev", "1")
        draft = drafts_dir / "article.md"
        draft.write_text("# 第一版成稿\n", encoding="utf-8")
        adv_rev = self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--stage", "reviewing",
                              "--artifact", "drafts:article.md", "--rev", "2")["result"]
        case_tpl = json.loads((ROOT / "packs/media/checklist.template.json").read_text(encoding="utf-8"))
        mcase = self.run_wf("--work", "studio", "case", "create", "--title", "成品交付质检清单", "--input", "-",
                            payload=json.dumps(case_tpl))["result"]
        self.run_wf("--work", "studio", "case", "publish", mcase["id"], "--rev", "1")
        self.run_wf("--work", "studio", "task", "link", mtask["id"], "--link", f"{mcase['id']}@1", "--rev", "3")
        self.run_wf("--work", "studio", "verify", "record", "--task", mtask["id"],
                    "--candidate", adv_rev["artifact_digest"], "--case", f"{mcase['id']}@1", "--input", "-",
                    payload=json.dumps({"samples": {f"{mcase['id']}@1": {"status": "pass"}}}))
        chk_pre = self.run_wf("--work", "studio", "task", "check", mtask["id"], code=4)["result"]
        digest_v1 = chk_pre["review_digest"]
        self.assertTrue(digest_v1)
        # 错 digest 报 CONFLICT 并给出 expected_digest
        bad_sig = self.run_wf("--work", "studio", "task", "signoff", mtask["id"], "--rev", "4", "--digest", "wrong-digest", code=3)["error"]
        self.assertEqual(bad_sig["code"], "CONFLICT")
        self.assertEqual(bad_sig["expected_digest"], digest_v1)
        # --dry-run 不落盘
        dry_sig = self.run_wf("--work", "studio", "task", "signoff", mtask["id"], "--rev", "4", "--digest", digest_v1, "--dry-run")
        self.assertTrue(dry_sig["dry_run"])
        self.assertFalse((self.root / f"work/studio/config/reviews/{mtask['id']}.json").exists())
        # 正式受管签收 -> task check 就绪
        sig = self.run_wf("--work", "studio", "task", "signoff", mtask["id"], "--rev", "4", "--digest", digest_v1)["result"]
        self.assertTrue(sig["signed"])
        self.assertTrue(self.run_wf("--work", "studio", "task", "check", mtask["id"])["result"]["ready"])
        # 修改成品 -> 立刻触发 artifact_changed，旧签收失效
        draft.write_text("# 签收后私改内容\n", encoding="utf-8")
        tampered = self.run_wf("--work", "studio", "task", "check", mtask["id"], code=4)["result"]
        self.assertIn("artifact_changed", tampered["gaps"])
        # 重新锁快照 + 复检 + 重新签收 + 完结
        adv_v2 = self.run_wf("--work", "studio", "task", "advance", mtask["id"], "--artifact", "drafts:article.md", "--rev", "4")["result"]
        self.run_wf("--work", "studio", "verify", "record", "--task", mtask["id"],
                    "--candidate", adv_v2["artifact_digest"], "--case", f"{mcase['id']}@1", "--input", "-",
                    payload=json.dumps({"samples": {f"{mcase['id']}@1": {"status": "pass"}}}))
        digest_v2 = self.run_wf("--work", "studio", "task", "check", mtask["id"], code=4)["result"]["review_digest"]
        self.assertNotEqual(digest_v1, digest_v2)
        self.run_wf("--work", "studio", "task", "signoff", mtask["id"], "--rev", "5", "--digest", digest_v2)
        done_m = self.run_wf("--work", "studio", "task", "complete", mtask["id"], "--rev", "5", "--conclusion", "用户已终审批准")["result"]
        self.assertEqual(done_m["status"], "done")

        # 5. P0 回归：只读沙箱下 index.db/目录不可写且源文件已变更时，所有只读查询自动无损降级 :memory:，绝不报 INVALID_DATA
        shop_db_dir = self.root / "tmp/cache/sqlite/shop"
        shop_db = shop_db_dir / "index.db"
        self.assertTrue(shop_db.exists())
        p1_file = self.root / f"work/shop/plans/{p1['id']}.md"
        p1_file.write_text(p1_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        shop_db.chmod(0o444)
        shop_db_dir.chmod(0o555)
        try:
            self.assertTrue(self.run_wf("--work", "shop", "context")["ok"])
            self.assertEqual(self.run_wf("--work", "shop", "plan", "show", p1["id"], "--outline")["result"]["headings"], ["背景", "方案"])
            self.assertEqual(len(self.run_wf("--work", "shop", "search", "--query", "大方案")["result"]["items"]), 2)
        finally:
            shop_db_dir.chmod(0o755)
            shop_db.chmod(0o644)

        # 6. P0/P2 回归：case create 与 verify record --help 示例可直接 --dry-run 通过；wf-code-review 描述不截断；stderr 脱敏用户主目录
        self.assertTrue(self.run_wf("--work", "shop", "case", "create", "--repo", "backend", "--title", "帮助示例检查",
                                    "--dry-run", "--input", "-", payload=json.dumps({"body": "质检说明", "rules": {"runner": "checklist-v1"}}))["ok"])
        self.assertTrue(self.run_wf("--work", "shop", "verify", "record", "--observation", "--env", "prod", "--candidate", "v1",
                                    "--dry-run", "--input", "-",
                                    payload=json.dumps({"summary": "inspection", "window": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z", "coverage": True}}))["ok"])
        rev_skill = next(s for s in c_ctx["skills"] if s["name"] == "wf-code-review")
        self.assertFalse(rev_skill["description"].endswith("..."))
        from workflow import diagnostics as wf_diag
        mac_sample = "fatal: unable to access '" + "/" + "Users" + "/alice/.config/git/conf'"
        self.assertEqual(wf_diag.sanitize_stderr(mac_sample), "fatal: unable to access '~/.config/git/conf'")
        linux_sample = "fatal: unable to access '" + "/" + "home" + "/alice/.config/git/conf'"
        self.assertEqual(wf_diag.sanitize_stderr(linux_sample),
                         "fatal: unable to access '~/.config/git/conf'")
        # P1-3 回归：URL 内嵌账号密码与令牌脱敏
        self.assertEqual(
            wf_diag.sanitize_stderr("fatal: unable to access 'https://alice:s3cr3t@github.com/org/repo.git/'"),
            "fatal: unable to access 'https://[REDACTED]@github.com/org/repo.git/'",
        )
        self.assertEqual(
            wf_diag.sanitize_stderr("fatal: Authentication failed for 'https://my-token@example.com/a.git'"),
            "fatal: Authentication failed for 'https://[REDACTED]@example.com/a.git'",
        )

        # P1-1 回归：批量 plan show --view review 严格白名单（无 status/reason/rev），且盲审 related 中 issue 不给 read_hint
        self.run_wf("--work", "shop", "plan", "archive", p2["id"], "--rev", "1", "--reason", "内部归档结论：二轮审查通过")
        batch_rev = self.run_wf("--work", "shop", "plan", "show", p1["id"], p2["id"], "--view", "review")["result"]
        self.assertEqual(batch_rev["view"], "review")
        for it in batch_rev["items"]:
            for hidden in ("status", "reason", "rev"):
                self.assertNotIn(hidden, it)
        t_with_iss = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--title", "关联问题的盲审隔离",
                                 "--link", iss["id"], "--link", p1["id"])["result"]
        rev_iss = self.run_wf("--work", "shop", "context", "--task", t_with_iss["id"], "--view", "review")["result"]
        rel_by_kind = {r["kind"]: r for r in rev_iss["related"]}
        self.assertNotIn("read_hint", rel_by_kind["issue"])
        self.assertNotIn("status", rel_by_kind["issue"])
        self.assertIn("--view review", rel_by_kind["plan"]["read_hint"])

        # P1-2 回归：结案后远端 verify record 不得 --supersedes 替换结案前验证
        t_bound = self.run_wf("--work", "shop", "task", "create", "--repo", "backend", "--type", "review",
                              "--env", "prod", "--candidate", "rel-1", "--title", "跨结案边界更正防护",
                              "--acceptance", "核验上线")["result"]
        pre_ver = self.run_wf("--work", "shop", "verify", "record", "--task", t_bound["id"], "--env", "prod",
                              "--candidate", "rel-1", "--input", "-", payload=json.dumps({"summary": "smoke"}), code=4)["result"]
        self.run_wf("--work", "shop", "task", "complete", t_bound["id"], "--rev", "1", "--conclusion", "已复核")
        cross_err = self.run_wf("--work", "shop", "verify", "record", "--task", t_bound["id"], "--env", "prod",
                                "--candidate", "rel-1", "--supersedes", pre_ver["id"], "--input", "-",
                                payload=json.dumps({"summary": "smoke"}), code=2)["error"]
        self.assertEqual(cross_err["code"], "INVALID_INPUT")
        self.assertIn("结案边界", cross_err["message"])

        # P2-2 回归：task signoff 不再接受无效的 --key 参数
        self.assertEqual(
            self.run_wf("--work", "studio", "task", "signoff", mtask["id"], "--rev", "5",
                        "--digest", "x", "--key", "k1", code=2)["error"]["code"],
            "INVALID_INPUT",
        )

    def test_all_packs_have_descriptions_and_general_pack_end_to_end(self):
        # 1. 仓内全部 packs/*/workflow.json 均含非空 description 且解析无错
        pack_dirs = sorted(
            p for p in (ROOT / "packs").iterdir()
            if p.is_dir() and not p.name.startswith(".") and (p / "workflow.json").is_file()
        )
        pack_names = [p.name for p in pack_dirs]
        has_general = (ROOT / "packs/general/workflow.json").is_file()
        self.assertIn("coding", pack_names)
        if has_general:
            self.assertIn("general", pack_names)
        for pdir in pack_dirs:
            spec = wf_packs.pack_workflow(pdir.name, root=ROOT)
            self.assertTrue(isinstance(spec.description, str) and spec.description.strip(), pdir.name)
            self.assertLessEqual(len(spec.description), 240, pdir.name)
            self.assertNotIn("\0", spec.description, pdir.name)
        if "training" in pack_names:
            t_spec = wf_packs.pack_workflow("training", root=ROOT)
            self.assertIn("健身训练", t_spec.description)
            self.assertIn("非 AI 模型训练", t_spec.description)

        # description 可选向后兼容与非法值校验
        base_pack_name = "general" if has_general else "coding"
        base_pack = wf_packs.pack_workflow(base_pack_name, root=ROOT)
        inherited = wf_packs.parse_workflow_dict({"schema": 1}, expected_pack=base_pack_name, base=base_pack)
        self.assertEqual(inherited.description, base_pack.description)
        minimal = wf_packs.parse_workflow_dict({
            "schema": 1,
            "pack": "tiny",
            "default_task_type": "work",
            "entities": ["task"],
            "task_types": {
                "work": {
                    "initial_stage": "active",
                    "requires_resource": False,
                    "stages": {"active": {"label": "进行中", "allow_complete": True}},
                }
            },
        })
        self.assertEqual(minimal.description, "")
        for bad_desc in ("", "   ", 123, "x" * 241, "bad\0desc"):
            with self.assertRaises(core.Error) as ctx:
                wf_packs.parse_workflow_dict({"schema": 1, "description": bad_desc}, expected_pack=base_pack_name, base=base_pack)
            self.assertEqual(ctx.exception.code, "INVALID_DATA")

        if not has_general:
            return

        # 2. packs/general/ 端到端闭环：无仓 init -> plan/task -> 缺 conclusion 被拦 -> 补 conclusion 结案 -> doctor --strict 0/0
        init_res = self.run_wf("init", "study-demo", "--pack", "general", "--no-repo")
        self.assertEqual(init_res["result"]["pack"], "general")
        self.assertEqual(init_res["result"]["repos"], [])

        plan = self.run_wf(
            "--work", "study-demo", "plan", "create", "--title", "第一阶段学习路线",
            "--input", "-", payload=json.dumps({"body": "## 目标\n完成预研与对比结论。"}),
        )["result"]
        task = self.run_wf(
            "--work", "study-demo", "task", "create", "--title", "对比实验 A 与 B",
            "--link", plan["id"],
        )["result"]
        self.assertEqual(task["type"], "work")
        self.assertEqual(task["status"], "active")
        self.assertEqual(task["repos"], [])

        # 方案未确认且缺 conclusion 时同时被防抢跑守卫与结案门禁拦住
        chk_missing = self.run_wf("--work", "study-demo", "task", "check", task["id"], code=4)["result"]
        self.assertIn("missing_conclusion", chk_missing["gaps"])
        self.assertIn(f"plan:{plan['id']}:plan_unconfirmed", chk_missing["gaps"])
        comp_blocked = self.run_wf("--work", "study-demo", "task", "complete", task["id"], "--rev", "1", code=4)
        self.assertIn("missing_conclusion", comp_blocked["error"]["gaps"])
        self.assertIn(f"plan:{plan['id']}:plan_unconfirmed", comp_blocked["error"]["gaps"])

        # 仅补 conclusion 但方案仍为 draft 时，仍禁止抢跑结案
        comp_unconfirmed = self.run_wf(
            "--work", "study-demo", "task", "complete", task["id"], "--rev", "1",
            "--conclusion", "实验 A 吞吐高 20%，选型方案 A。", code=4,
        )
        self.assertIn(f"plan:{plan['id']}:plan_unconfirmed", comp_unconfirmed["error"]["gaps"])

        # 确认方案后自动解锁，写 conclusion 顺利结案
        self.run_wf("--work", "study-demo", "plan", "confirm", plan["id"], "--rev", str(plan["rev"]))
        done = self.run_wf(
            "--work", "study-demo", "task", "complete", task["id"], "--rev", "1",
            "--conclusion", "实验 A 吞吐高 20%，选型方案 A。",
        )["result"]
        self.assertEqual(done["status"], "done")

        # doctor --strict 0 errors / 0 warnings
        p = subprocess.run(
            [sys.executable, "-B", "scripts/doctor.py", "--root", str(self.root), "--strict", "--json"],
            cwd=self.root, capture_output=True, text=True, env=dict(self.env, WF_WORK="study-demo"),
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        report = json.loads(p.stdout)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])


if __name__ == "__main__":
    unittest.main()
