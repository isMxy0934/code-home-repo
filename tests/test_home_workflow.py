"""在临时目录验证工作树管理脚本，不访问业务仓，不操作 Docker。"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, "-c", "user.name=Test",
        "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false", *args], text=True).strip()


class RemoteBranch(IsolatedTest):
    def setUp(self):
        super().setUp()
        scripts_dir = self.root / "scripts"
        scripts_dir.mkdir(parents=True)
        self.script = scripts_dir / "worktree.sh"
        shutil.copy2(HOME / "scripts/worktree.sh", self.script)
        shutil.copy2(HOME / "scripts/project.py", scripts_dir / "project.py")
        self.local, self.peer = self.root / "local", self.root / "peer"
        self.tree = self.root / "trees/demo/topic"
        remote = self.root / "upstream.git"
        git(self.root, "init", "-qb", "main", "--bare", remote)
        git(self.root, "init", "-qb", "main", self.local)
        git(self.local, "commit", "--allow-empty", "-qm", "base")
        git(self.local, "remote", "add", "origin", remote)
        git(self.local, "push", "-q", "origin", "main", "main:topic")
        git(self.root, "clone", "-q", remote, self.peer)
        git(self.peer, "switch", "-q", "topic")
        git(self.peer, "commit", "--allow-empty", "-qm", "new tip")
        git(self.peer, "push", "-q", "origin", "topic")
        item = dict(name="demo", alias="demo", path=str(self.local), defaultBranch="main", mode="active")
        cfg = self.root / "work/demo/config/repos.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(dict(worktreeBaseDir=str(self.root / "trees"), repos=[item])))

    def add(self, *flags):
        return subprocess.run([self.script, "add", "demo", "topic", *flags], capture_output=True, text=True)

    def assert_latest(self):
        result = self.add()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), git(self.peer, "rev-parse", "HEAD"))

    def test_stale_tracking_ref(self):
        self.assert_latest()

    def test_unseen_remote(self):
        git(self.local, "branch", "-rdq", "origin/topic")
        self.assert_latest()

    def test_behind_local_is_not_overwritten(self):
        git(self.local, "branch", "topic", "main")
        self.assertNotEqual(self.add().returncode, 0)
        self.assertFalse(self.tree.exists())
        self.assertEqual(git(self.local, "rev-parse", "topic"), git(self.local, "rev-parse", "main"))

    def test_ahead_local_is_checked_out_with_unpushed_commit(self):
        git(self.local, "fetch", "-q", "origin", "topic")
        git(self.local, "switch", "-qc", "topic", "origin/topic")
        git(self.local, "commit", "--allow-empty", "-qm", "unpushed")
        tip = git(self.local, "rev-parse", "HEAD")
        git(self.local, "switch", "-q", "main")
        result = self.add()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), tip)

    def test_divergent_local_is_preserved(self):
        git(self.local, "switch", "-qc", "topic")
        git(self.local, "commit", "--allow-empty", "-qm", "local work")
        tip = git(self.local, "rev-parse", "HEAD")
        git(self.local, "switch", "-q", "main")
        self.assertNotEqual(self.add().returncode, 0)
        self.assertFalse(self.tree.exists())
        self.assertEqual(git(self.local, "rev-parse", "topic"), tip)

    def test_offline_uses_cached_ref(self):
        result = self.add("--no-fetch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), git(self.local, "rev-parse", "main"))

    def test_deleted_remote_does_not_resurrect_old_tip(self):
        git(self.peer, "push", "-q", "origin", "HEAD:main", ":topic")
        result = self.add()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), git(self.peer, "rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
