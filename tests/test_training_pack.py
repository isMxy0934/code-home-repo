"""验证薄层 training Pack：发现/注册/MCP、无仓初始化、跨 Pack 隔离、厂商词/隐私防回退与公开导出清理。"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from _fast_cli import run_wf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import export_public  # noqa: E402
from workflow import mcp_tools, packs as wf_packs, registry  # noqa: E402


def _vendor_and_pii_patterns():
    # 采用分段拼接避免测试文件自身命中公开导出禁用词扫描。
    return (
        ("vendor:xj", re.compile("".join(("xun", "ji")), re.I)),
        ("vendor:mf_u", re.compile("".join(("mi_", "fitness")), re.I)),
        ("vendor:mf_h", re.compile("".join(("mi-", "fitness")), re.I)),
        ("vendor:xm", re.compile("".join(("xiao", "mi")), re.I)),
        ("vendor:mr", re.compile("".join(("运动", "晨报")))),
        ("pii:mac_path", re.compile(r"/" + r"Users/[A-Za-z0-9._-]+/")),
        ("pii:linux_path", re.compile(r"/" + r"home/[A-Za-z0-9._-]+/")),
        ("pii:email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    )


@unittest.skipUnless((ROOT / "packs/training/workflow.json").is_file(), "公开导出仓不含 packs/training")
class TrainingPackDiscoveryAndIsolationTests(unittest.TestCase):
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

    def run_wf(self, *args, payload=None, code=0):
        p = run_wf(self.root, args, payload=payload, cwd=self.root, env=self.env, timeout=20)
        self.assertEqual(p.returncode, code, (args, p.stdout[:1500], p.stderr))
        return json.loads(p.stdout)

    def test_pack_workflow_discovery_registry_and_mcp(self):
        loaded = wf_packs.pack_workflow("training", root=ROOT)
        self.assertEqual(loaded, registry.get_workflow("training"))
        self.assertEqual(loaded.pack, "training")
        self.assertEqual(loaded.default_task_type, "coach")
        self.assertEqual(set(loaded.task_types), {"coach"})
        coach = loaded.task_type("coach")
        self.assertFalse(coach.requires_resource)
        self.assertEqual(coach.initial_stage, "assessing")
        self.assertEqual(set(coach.stages), {"assessing", "reviewing"})
        self.assertEqual(loaded.immutable_guards.get("coach"), ("no_blocker",))
        self.assertTrue(coach.stages["assessing"].allow_complete)
        self.assertTrue(coach.stages["reviewing"].allow_complete)

        for sname, expected_skill in (("assessing", "training-coach"), ("reviewing", "training-review")):
            self.assertIn(expected_skill, coach.stages[sname].skills)
            resolved = wf_packs.resolve_skill_path(expected_skill, {"name": "coach-demo", "pack": "training"}, root=ROOT)
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["scope"], "pack")

        svc = mcp_tools.HomeWorkflowService(root=ROOT)
        self.assertIn("training", [p["name"] for p in svc._available_packs()])

    def test_no_repo_init_context_skill_override_isolation_and_task_flow(self):
        init_res = self.run_wf("init", "coach-demo", "--pack", "training", "--no-repo")
        self.assertTrue(init_res["ok"])
        self.assertEqual(init_res["result"]["pack"], "training")
        self.assertEqual(init_res["result"]["repos"], [])

        show_res = self.run_wf("--work", "coach-demo", "work", "show")
        self.assertEqual(show_res["result"]["pack"], "training")
        self.assertEqual(show_res["result"]["repos"], [])

        ctx = self.run_wf("--work", "coach-demo", "context")["result"]
        self.assertEqual(ctx["pack"], "training")
        self.assertEqual(ctx["pack_rules"]["path"], "packs/training/rules.md")
        self.assertEqual(ctx["work_rules"]["path"], "work/coach-demo/config/rules.md")
        skill_map = {s["name"]: s for s in ctx["skills"]}
        self.assertEqual(skill_map["training-coach"]["scope"], "pack")
        self.assertEqual(skill_map["training-review"]["scope"], "pack")
        self.assertNotIn("wf-develop", skill_map)
        self.assertNotIn("media-draft", skill_map)

        doc_env = dict(self.env, WF_WORK="coach-demo")
        p = subprocess.run(
            [sys.executable, "-B", "scripts/doctor.py", "--root", str(self.root), "--strict", "--json"],
            cwd=self.root, capture_output=True, text=True, env=doc_env,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        report = json.loads(p.stdout)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])

        override_dir = self.root / "work/coach-demo/skills/training-coach"
        override_dir.mkdir(parents=True)
        (override_dir / "SKILL.md").write_text(
            "---\nname: training-coach\ndescription: 私有工作空间覆盖教练技能\n---\n# Custom\n",
            encoding="utf-8",
        )
        ctx_override = self.run_wf("--work", "coach-demo", "context")["result"]
        override_map = {s["name"]: s for s in ctx_override["skills"]}
        self.assertEqual(override_map["training-coach"]["scope"], "work")
        self.assertEqual(override_map["training-coach"]["path"], "work/coach-demo/skills/training-coach/SKILL.md")

        self.assertIsNone(wf_packs.resolve_skill_path("training-coach", {"name": "acme", "pack": "coding"}, root=self.root))
        self.assertIsNone(wf_packs.resolve_skill_path("training-review", {"name": "studio", "pack": "media"}, root=self.root))

        created = self.run_wf("--work", "coach-demo", "task", "create", "--title", "合成周中负荷评估")["result"]
        self.assertEqual(created["type"], "coach")
        self.assertEqual(created["status"], "assessing")
        adv = self.run_wf(
            "--work", "coach-demo", "task", "advance", created["id"],
            "--stage", "reviewing", "--rev", str(created["rev"]),
        )["result"]
        self.assertEqual(adv["status"], "reviewing")
        done = self.run_wf(
            "--work", "coach-demo", "task", "complete", created["id"],
            "--rev", str(adv["rev"]), "--conclusion", "已完成只读复盘并记录下一次验证条件",
        )["result"]
        self.assertEqual(done["status"], "done")

    def test_static_vendor_agnostic_frontmatter_export_and_local_coach(self):
        pack_dir = ROOT / "packs/training"
        expected_files = {
            "README.md",
            "workflow.json",
            "rules.md",
            "rules.template.md",
            "skills/training-coach/SKILL.md",
            "skills/training-review/SKILL.md",
        }
        actual_files = {p.relative_to(pack_dir).as_posix() for p in pack_dir.rglob("*") if p.is_file()}
        self.assertEqual(actual_files, expected_files)

        patterns = _vendor_and_pii_patterns()
        for fpath in [pack_dir / rel for rel in sorted(expected_files)] + [Path(__file__).resolve()]:
            text = fpath.read_text(encoding="utf-8")
            for label, pat in patterns:
                self.assertIsNone(pat.search(text), f"{fpath.name} 命中禁止规则 {label}")
            if fpath.name == "SKILL.md":
                head = re.match(r"^---\n(.*?)\n---(?:\n|$)", text, re.S)
                self.assertIsNotNone(head, f"{fpath} 缺少 frontmatter")
                keys = re.findall(r"^([a-zA-Z0-9_-]+):", head[1], re.M)
                self.assertEqual(keys, ["name", "description"], f"{fpath} frontmatter 必须严格仅含 name/description")
                for link in re.findall(r"\]\(([^) ]+)\)", text):
                    if link.startswith(("#", "http:", "https:", "mailto:")) or "<" in link:
                        continue
                    self.assertTrue(fpath.parent.joinpath(link.split("#")[0]).exists(), f"{fpath} 断链: {link}")

        # 代表性结构断言：领域规则与技能保持只读边界和无编造原则
        rules_md = (pack_dir / "rules.md").read_text(encoding="utf-8")
        self.assertIn("只读", rules_md)
        self.assertIn("需重算", rules_md)

        # 公开导出 dry-run（含厂商禁用词）零命中且排除 work/
        dst = self.base / "public-out"
        vendor_denies = [
            "".join(("xun", "ji")),
            "".join(("mi_", "fitness")),
            "".join(("mi-", "fitness")),
            "".join(("xiao", "mi")),
            "".join(("运动", "晨报")),
        ]
        code, report = export_public.export_repo(
            ROOT, dst, deny_rules=vendor_denies, dry_run=True, use_default_deny=False,
        )
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])

        # 若本机存在私有 work/coach，校验其规则无裸缺失脚本路径且通过 doctor --strict
        local_coach_rules = ROOT / "work/coach/config/rules.md"
        if local_coach_rules.is_file():
            rules_text = local_coach_rules.read_text(encoding="utf-8")
            for ref in re.findall(
                r"(?<![\w/-])(?:\./)?((?:scripts|work|packs|\.agents)/[\w./-]+\.(?:md|sh|py|json))\b",
                rules_text,
            ):
                if "..." in ref:
                    continue
                self.assertTrue((ROOT / ref).is_file(), f"work/coach/config/rules.md 含裸缺失路径: {ref}")
            doc_env = dict(self.env, WF_WORK="coach")
            p = subprocess.run(
                [sys.executable, "-B", "scripts/doctor.py", "--root", str(ROOT), "--strict", "--json"],
                cwd=ROOT, capture_output=True, text=True, env=doc_env,
            )
            self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
            rep = json.loads(p.stdout)
            self.assertEqual(rep["errors"], [])
            self.assertEqual(rep["warnings"], [])


if __name__ == "__main__":
    unittest.main()
