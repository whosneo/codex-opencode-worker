import json
import tempfile
import time
import unittest
from pathlib import Path

import housekeeping
import isolate
import source_cache
import transfer


class SweepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.parent = root / "sources"
        self.parent.mkdir()
        self.trees = root / "worktrees"
        src = root / "src"
        src.mkdir()
        isolate._git(src, "init", "-q")
        (src / "file").write_text("initial")
        isolate._git(src, "add", "file")
        isolate._git(src, "-c", "user.name=test", "-c", "user.email=test@example.org",
                     "-c", "commit.gpgsign=false", "commit", "-qm", "initial")
        self.repo = transfer.restore(transfer.snapshot(src), self.parent)
        self.folder = root / ("b" * 32)
        self.folder.mkdir()
        self.wt = self.trees / self.folder.name / self.repo.name
        self.wt.parent.mkdir(parents=True)
        base = isolate.create(self.repo, self.wt)
        (self.folder / "meta").write_text(json.dumps(dict(
            cwd=str(self.repo), worktree=str(self.wt), base=base)))
        self.result = self.folder / "result"
        self.result.write_text('{"status":"completed"}')

    def run_sweep(self, weeks=5):
        return housekeeping.sweep(self.parent, self.trees, time.time() + weeks * 604800)

    def test_age_and_pin(self):
        self.run_sweep(0)
        self.assertTrue(self.wt.exists())
        source_cache.remember(self.parent, "c" * 64, self.repo)
        self.assertEqual(self.run_sweep(), {"worktrees": 1, "snapshots": 0})
        self.assertTrue(self.repo.exists())

    def test_expired(self):
        self.assertEqual(self.run_sweep(), {"worktrees": 1, "snapshots": 1})
        self.assertFalse(self.repo.exists())

    def test_protect_results(self):
        (self.wt / "file").write_text("unmerged")
        self.run_sweep()
        self.assertEqual((self.wt / "file").read_text(), "unmerged")
        (self.wt / "file").write_text("initial")
        self.result.write_text('{"status":"failed"}')
        self.run_sweep()
        self.assertTrue(self.wt.exists())
        self.result.unlink()
        self.run_sweep()
        self.assertTrue(self.wt.exists())

    def test_recent_and_locked_worktrees(self):
        other = self.trees / ("d" * 32) / self.repo.name
        other.parent.mkdir()
        isolate.create(self.repo, other)
        isolate._git(self.repo, "worktree", "lock", str(self.wt))
        self.run_sweep()
        self.assertTrue(self.wt.exists())
        isolate._git(self.repo, "worktree", "unlock", str(self.wt))
        self.run_sweep()
        self.assertFalse(self.wt.exists())
        self.assertTrue(other.exists())
        self.assertTrue(self.repo.exists())

    def test_untracked_and_ignored(self):
        (self.wt / "notes").write_text("pending")
        self.run_sweep()
        self.assertTrue(self.wt.exists())
        (self.repo / ".git/info/exclude").write_text("notes\n")
        self.run_sweep()
        self.assertEqual((self.wt / "notes").read_text(), "pending")

    def test_different_original_head_is_protected(self):
        gitdir = Path(isolate._git(self.wt, "rev-parse", "--absolute-git-dir").decode().strip())
        (gitdir / "ORIG_HEAD").write_text("1" * 40 + "\n")
        self.run_sweep()
        self.assertTrue(self.wt.exists())
