import json
import unittest
from unittest.mock import patch

import control
import isolate
import saved
import sync_jobs
import test_housekeeping


class SavedTests(unittest.TestCase):
    def setUp(self):
        fixture = test_housekeeping.SweepTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.parent.parent
        self.job = fixture.folder.name
        self.repo = fixture.repo
        self.wt = fixture.wt
        self.base = json.loads((fixture.folder / "meta").read_text())["base"]
        (self.wt / "file").write_text("development")
        (self.wt / "new").write_bytes(b"\x00new")
        self.data = isolate.diff(self.wt, self.base)
        self.marker = dict(id=self.job, digest=saved.digest(self.data), commit="a" * 40)

    def register(self):
        from pathlib import Path

        # Use the same canonical layout as remote snapshots.
        with patch.object(sync_jobs, "RECEIPTS", self.root / "receipts"), patch.object(
            Path, "home", return_value=self.root
        ):
            self.fixture.trees = self.root / ".codex/worktrees"
            path = self.fixture.trees / self.job / self.repo.name
            path.parent.mkdir(parents=True)
            isolate._git(self.repo, "worktree", "move", str(self.wt), str(path))
            self.wt = path
            meta = self.fixture.folder / "meta"
            meta.write_text(json.dumps(dict(cwd=str(self.repo), worktree=str(path), base=self.base)))
            self.assertEqual(saved.mark(self.marker), {"marked": self.job})

    def test_release_only_after_delay(self):
        self.register()
        self.assertEqual(self.fixture.run_sweep(0)["worktrees"], 0)
        self.assertTrue((self.wt / "new").is_file())
        self.assertEqual(self.fixture.run_sweep(2)["worktrees"], 1)
        self.assertFalse(self.wt.exists())

    def test_changed_result_survives(self):
        self.register()
        (self.wt / "file").write_text("later")
        self.assertEqual(self.fixture.run_sweep()["worktrees"], 0)
        self.assertEqual((self.wt / "file").read_text(), "later")

    def test_prior_head_blocks_reversal(self):
        self.register()
        from pathlib import Path
        gitdir = Path(isolate._git(self.wt, "rev-parse", "--absolute-git-dir").decode().strip())
        (gitdir / "ORIG_HEAD").write_text("e" * 40 + "\n")
        self.assertEqual(self.fixture.run_sweep()["worktrees"], 0)
        self.assertEqual((self.wt / "file").read_text(), "development")

    def test_locked_worktree_is_not_reversed(self):
        self.register()
        isolate._git(self.repo, "worktree", "lock", str(self.wt))
        self.assertEqual(self.fixture.run_sweep()["worktrees"], 0)
        self.assertEqual((self.wt / "file").read_text(), "development")

    def test_successor_invalidates_proof(self):
        self.register()
        (self.fixture.folder / "successor").write_text("c" * 32)
        self.assertEqual(self.fixture.run_sweep()["worktrees"], 0)
        self.assertTrue((self.wt / "new").is_file())

    def test_mismatched_evidence_does_not_mark(self):
        args = dict(ids=[self.job], saved_sha256="0" * 64, saved_commit="a" * 40)
        records = ([self.job], [{"host": "dev"}], str(self.repo), self.base)
        with patch.object(sync_jobs, "_records", return_value=records), patch.object(
            sync_jobs, "exports", return_value=[self.data]
        ), patch.object(saved.remote, "forward") as send:
            with self.assertRaises(ValueError):
                saved.confirm(args)
            send.assert_not_called()

    def test_confirm_commit_with_exact_tree(self):
        import base64
        import merge

        project = self.root / "project"
        isolate._git(self.repo, "clone", "-q", str(self.repo), str(project))
        merge.apply(project, self.base, self.data)
        isolate._git(project, "add", "-A")
        isolate._git(project, "-c", "user.name=test", "-c", "user.email=test@example.org",
                     "-c", "commit.gpgsign=false", "commit", "-qm", "saved")
        commit = isolate._git(project, "rev-parse", "HEAD").decode().strip()
        args = dict(ids=[self.job], saved_sha256=saved.digest(self.data), saved_commit=commit)
        records = ([self.job], [{"host": "dev"}], str(project), self.base)
        with patch.object(sync_jobs, "_records", return_value=records), patch.object(
            saved.remote, "forward", side_effect=[
                base64.b64encode(self.data).decode(), {"marked": self.job}
            ]
        ) as send:
            self.assertEqual(control.rpc("gather", args, None)["marked"], [self.job])
            send.assert_called_with("dev", "_saved", dict(self.marker, commit=commit))

    def test_coordinator_only(self):
        for args in (dict(host="remote"), dict(id=self.job), dict(verify=["true"]),
                     dict(id=self.job, apply_sha256="x", ids=[self.job])):
            with self.assertRaises(ValueError):
                control.rpc("integrate", args, None)
        (self.fixture.folder / "meta").write_text('{"integration":{"ids":[]}}')
        with self.assertRaisesRegex(ValueError, "integrate"):
            control.review(self.fixture.folder, {"apply_sha256": "x"})
