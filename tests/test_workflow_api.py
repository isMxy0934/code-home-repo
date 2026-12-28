"""冻结 CLI v1 的调用面。添加选项无需改快照，更改已冻结的名称或参数需兼容性评审。"""
import argparse
from pathlib import Path
import tempfile
from unittest.mock import patch
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow.cli import parser
from workflow import core, operations
from workflow.workspace import Workspace
import wf_ui

# 只列对外承诺的业务调用。通用选项在下方集中检查。
V1 = {
    "work": "list resolve show rules create archive restore",
    "repo": "list resolve register",
    "resource": "list resolve register",
    "task": "list show create resolve context link advance check summary signoff complete deliver cancel",
    "issue": "list show history record observe decide",
    "plan": "list show create revise confirm archive",
    "case": "list show create validate revise publish suite recommend retire",
    "suite": "list show",
    "idea": "list show create promote archive",
    "verify": "list show record run compare",
    "env": "list show start stop test clear",
    "retro": "pending reviewed remind stats run-log",
    "gate": "run check push land",
    "worktree": "list add remove prune",
    "index": "rebuild",
    "feedback": "list show record archive",
}
FLAGS = {
    "init": "pack no-repo repo-path ref-path dir-path ref-dir-path worktree-dir local-origin closed-loop protected-path dry-run",
    "demo": "setup dry-run",
    "resource list": "kind",
    "work show": "with-context",
    "dashboard": "stale-days",
    "context": "task view resource topic limit tree",
    "retro stats": "days all",
    "retro run-log": "outcome reason task mode",
    "task create": "repo title link suite type env candidate acceptance branch pr level risk",
    "gate run": "task review reviewer review-of clean",
    "gate check": "task",
    "gate push": "task",
    "gate land": "task",
    "worktree add": "task",
    "env test": "task clean",
    "task check": "closeout",
    "task summary": "format",
    "task complete": "review reviewer review-of pr conclusion",
    "task deliver": "pr conclusion note",
    "task signoff": "digest",
    "task context": "branch repo query issue task pr commit",
    "task resolve": "branch repo query issue task pr commit",
    "task advance": "stage env suite add-repo title body candidate decision acceptance conclusion branch blocker case pr level risk reason review reviewer review-of resolve-review waive-review tree deployed-at deploy-version deploy-source deploy-note artifact",
    "task link": "link suite",
    "issue record": "repo title fingerprint priority link reason",
    "issue show": "recent all",
    "issue update": "priority reason",
    "issue decide": "status reason external-fix verify",
    "plan show": "section version outline view",
    "plan revise": "section input",
    "case show": "version",
    "case suite": "case rev",
    "case recommend": "task tag",
    "suite show": "version expand",
    "verify run": "task case suite baseline candidate env config dataset supersedes",
    "verify record": "task case suite baseline candidate env config observation supersedes input",
}


def commands(p, prefix=""):
    for action in p._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                key = (prefix + " " + name).strip()
                yield key, sub
                yield from commands(sub, key)


class PublicAPI(unittest.TestCase):
    def setUp(self):
        self.cli = parser(operations.tree_flags(Workspace().works.values()))
        self.commands = dict(commands(self.cli))

    def test_atomic_failure_and_user_edit_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "records" / "demo.md"
            with patch.object(core, "ROOT", root):
                core.publish(path, "旧版")
                with patch.object(core.os, "replace", side_effect=OSError("本次写入中断")):
                    with self.assertRaises(OSError):
                        core.publish(path, "新版", before="旧版")
                self.assertEqual(path.read_text(), "旧版")
                self.assertEqual(list(path.parent.iterdir()), [path])
                path.write_text("用户刚刚更新过")
                with self.assertRaises(core.Error) as error:
                    core.publish(path, "新版", before="旧版")
                self.assertEqual(error.exception.code, "CONFLICT")
                self.assertEqual(path.read_text(), "用户刚刚更新过")

    def test_v1_command_names_and_options(self):
        self.assertTrue({"--json", "--work"}.issubset(self.cli._option_string_actions))
        expected = {f"{group} {verb}" for group, verbs in V1.items() for verb in verbs.split()}
        for name in sorted(expected | {"dashboard", "context", "doctor", "search", "status", "init", "demo"}):
            with self.subTest(command=name):
                cmd = self.commands[name]
                flags = set(FLAGS.get(name, "").split())
                if name.endswith(" list") and name.split()[0] not in ("repo", "resource", "work", "env", "worktree"):
                    flags.update("limit offset repo query status".split())
                if cmd.get_default("write"):
                    flags.add("dry-run")
                    if name != "task signoff":
                        flags.add("key")
                for flag in flags:
                    self.assertIn("--" + flag, cmd._option_string_actions)
                self.assertFalse(cmd.allow_abbrev)
        self.assertNotIn("--key", self.commands["task signoff"]._option_string_actions)
        for cmd in ("task advance", "task link", "task signoff", "task complete", "task deliver", "task cancel", "issue decide",
                    "issue observe", "plan revise", "plan archive", "plan confirm", "case publish",
                    "case revise", "case retire", "repo register", "resource register", "work archive", "work restore"):
            self.assertTrue(self.commands[cmd]._option_string_actions["--rev"].required, cmd)

    def test_agent_instructions_only_reference_live_commands(self):
        files = [ROOT / "AGENTS.md", ROOT / "README.md", ROOT / "docs/workflow.md",
                 *sorted((ROOT / ".agents/skills").glob("*/SKILL.md")),
                 *sorted((ROOT / "packs").glob("*/skills/*/SKILL.md")),
                 *sorted((ROOT / "work").glob("*/env/*/verification/*/SKILL.md"))]
        top_flags = set(self.cli._option_string_actions) | {"--help"}
        single_cmds = {"dashboard", "context", "doctor", "search", "status", "init", "demo", "ui"}
        live_commands = {**self.commands, "ui": wf_ui.build_parser()}
        for file in files:
            with self.subTest(file=file):
                content = file.read_text()
                self.assertNotRegex(content, r"work/(?:issues|verify|tasks|plans|ideas|cases)/|scripts/repos\.json")
                for command in re.findall(r"\./wf ([a-z]+(?: [a-z]+(?:-[a-z]+)*)?)", content):
                    if command.split()[0] not in single_cmds:
                        self.assertIn(command, live_commands)
                snippets = [m.group(1) for m in re.finditer(r"`([^`\n]*\./wf\b[^`\n]*)`", content)]
                in_fence, buf = False, ""
                for line in content.splitlines():
                    if line.strip().startswith("```"):
                        if buf:
                            snippets.append(buf)
                            buf = ""
                        in_fence = not in_fence
                        continue
                    if not in_fence:
                        continue
                    s = line.strip()
                    if s.startswith("#"):
                        continue
                    if buf:
                        buf += " " + s
                    elif "./wf" in s:
                        buf = s
                    if buf.endswith("\\"):
                        buf = buf[:-1].rstrip()
                    elif buf:
                        snippets.append(buf)
                        buf = ""
                for snip in snippets:
                    for part in re.split(r"&&|\|\||;|\|", snip):
                        match = re.search(r"\./wf\s+(.*)", part)
                        if not match:
                            continue
                        tokens = re.sub(r"\s+#.*$", "", match.group(1).strip()).split()
                        i = 0
                        while i < len(tokens) and tokens[i].split("=", 1)[0] in ("--work", "--json"):
                            flag = tokens[i].split("=", 1)[0]
                            i += 2 if flag == "--work" and "=" not in tokens[i] else 1
                        if i >= len(tokens) or not re.fullmatch(r"[a-z]+", tokens[i]):
                            continue
                        group = tokens[i]
                        if group in single_cmds:
                            cmd, idx = group, i + 1
                        elif i + 1 < len(tokens) and re.fullmatch(r"[a-z]+(?:-[a-z]+)*", tokens[i + 1]):
                            cmd, idx = f"{group} {tokens[i + 1]}", i + 2
                        else:
                            self.assertIn(group, live_commands, f"{file}: {snip}")
                            continue
                        self.assertIn(cmd, live_commands, f"{file}: {snip}")
                        valid_flags = set(live_commands[cmd]._option_string_actions) | top_flags
                        for tok in tokens[idx:]:
                            flag = tok.strip("[](),.").split("=", 1)[0]
                            if flag.startswith("--") and re.fullmatch(r"--[a-z][a-z0-9-]*", flag):
                                self.assertIn(flag, valid_flags, f"{file}: `{cmd}` 未知参数 {flag} ({snip})")
