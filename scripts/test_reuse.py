import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import reuse
import transfer

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}
GIT_ID = [
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
]


class ReuseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, cwd, *args, input=None, check=True):
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check and result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result

    def snapshot(self, name="snapshot-one", content="a\n"):
        source = self.base / ("source-" + name)
        source.mkdir()
        self.git(source, "init", "-q")
        (source / ".gitignore").write_text("*.log\n")
        (source / "file.txt").write_text(content)
        self.git(source, "add", "-A")
        self.git(source, *GIT_ID, "commit", "-q", "-m", "root")
        data = transfer.snapshot(source)
        parent = self.base / ("out-" + name)
        parent.mkdir()
        repo = transfer.restore(data, parent)
        return repo, data["tree"]

    def test_valid_snapshot_and_ignored_file(self):
        repo, tree = self.snapshot()
        self.assertTrue(reuse.reusable(repo, tree))
        self.assertTrue(reuse.reusable(str(repo), tree))

        (repo / "cache.log").write_text("ignored\n")
        self.assertFalse(reuse.reusable(repo, tree))

    def test_rejects_dirty_staged_and_untracked_files(self):
        repo, tree = self.snapshot()
        tracked = repo / "file.txt"
        original = tracked.read_text()

        tracked.write_text("changed\n")
        self.assertFalse(reuse.reusable(repo, tree))
        tracked.write_text(original)
        self.assertTrue(reuse.reusable(repo, tree))

        extra = repo / "extra.txt"
        extra.write_text("new\n")
        self.assertFalse(reuse.reusable(repo, tree))
        extra.unlink()
        self.assertTrue(reuse.reusable(repo, tree))

        staged = repo / "staged.txt"
        staged.write_text("staged\n")
        self.git(repo, "add", "staged.txt")
        self.assertFalse(reuse.reusable(repo, tree))

    def test_rejects_invalid_tree_hash(self):
        repo, tree = self.snapshot()
        other, other_tree = self.snapshot("snapshot-two", "other\n")
        invalid = [
            None,
            123,
            "",
            tree[:12],
            tree.upper(),
            "g" * len(tree),
            "0" * len(tree),
            tree + "0",
            tree[:-1],
            other_tree,
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertFalse(reuse.reusable(repo, value))
        self.assertTrue(reuse.reusable(other, other_tree))

    def test_requires_detached_root_commit(self):
        repo, tree = self.snapshot()
        self.git(repo, "checkout", "-q", "-B", "main", "HEAD")
        self.assertFalse(reuse.reusable(repo, tree))

        self.git(repo, "checkout", "-q", "--detach", "HEAD")
        self.assertTrue(reuse.reusable(repo, tree))

        self.git(repo, *GIT_ID, "commit", "-q", "--allow-empty", "-m", "child")
        self.assertFalse(reuse.reusable(repo, tree))

    def test_rejects_symlink_or_non_directory_git(self):
        repo, tree = self.snapshot()

        linked = self.base / "snapshot-linked"
        linked.symlink_to(repo, target_is_directory=True)
        self.assertFalse(reuse.reusable(linked, tree))

        fake = self.base / "snapshot-fake"
        fake.mkdir()
        (fake / "file.txt").write_text("a\n")
        (fake / ".git").symlink_to(repo / ".git", target_is_directory=True)
        self.assertFalse(reuse.reusable(fake, tree))

        gitfile = self.base / "snapshot-gitfile"
        gitfile.mkdir()
        (gitfile / ".git").write_text("gitdir: %s\n" % (repo / ".git"))
        self.assertFalse(reuse.reusable(gitfile, tree))

        plain = self.base / "plain"
        plain.mkdir()
        self.assertFalse(reuse.reusable(plain, tree))

    def test_allows_repository_with_other_worktree(self):
        repo, tree = self.snapshot()
        worktree = self.base / "linked-worktree"
        self.git(
            repo,
            "worktree",
            "add",
            "-q",
            "--detach",
            str(worktree),
            "HEAD",
        )
        self.assertTrue((worktree / ".git").is_file())
        self.assertTrue((repo / ".git").is_dir())
        self.assertTrue(reuse.reusable(repo, tree))
        self.assertFalse(reuse.reusable(worktree, tree))

    def test_rejects_fsck_failure(self):
        repo, tree = self.snapshot()
        self.assertTrue(reuse.reusable(repo, tree))
        broken = repo / ".git" / "refs" / "heads" / "broken"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("a" * len(tree) + "\n")
        self.assertFalse(reuse.reusable(repo, tree))

    def test_invalid_inputs_return_false_without_raising(self):
        repo, tree = self.snapshot()
        cases = [
            (self.base / "missing", tree),
            (None, tree),
            (42, tree),
            (repo / "file.txt", tree),
            (Path("relative"), tree),
            (self.base, tree),
            (repo, None),
        ]
        for repo_arg, tree_arg in cases:
            with self.subTest(repo=repo_arg, tree=tree_arg):
                self.assertFalse(reuse.reusable(repo_arg, tree_arg))


if __name__ == "__main__":
    unittest.main()
