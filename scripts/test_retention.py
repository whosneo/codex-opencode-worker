import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import retention

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class RetentionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, cwd, *args, input=None, env=None):
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            input=input,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result

    def commit_env(self):
        env = os.environ.copy()
        env.update(
            GIT_AUTHOR_NAME="snapshot",
            GIT_AUTHOR_EMAIL="snapshot@invalid",
            GIT_COMMITTER_NAME="snapshot",
            GIT_COMMITTER_EMAIL="snapshot@invalid",
        )
        return env

    def init_repo(self, name, files=None):
        repo = self.base / name
        repo.mkdir()
        self.git(repo, "init", "-q")
        for path, content in (files or {"tracked.txt": "base\n"}).items():
            (repo / path).write_text(content)
        self.git(repo, "add", "-A")
        return repo

    def commit_tree(self, repo, message=b"snapshot\n", parent=None):
        tree = self.git(repo, "write-tree").stdout.decode().strip()
        args = ["commit-tree", tree]
        if parent:
            args.extend(["-p", parent])
        return (
            self.git(repo, *args, input=message, env=self.commit_env())
            .stdout.decode()
            .strip()
        )

    def checkout(self, repo, commit):
        self.git(
            repo,
            "checkout",
            "-q",
            "--detach",
            commit,
            env=self.commit_env(),
        )

    def snapshot(self, name="repo", message=b"snapshot\n", files=None):
        repo = self.init_repo(name, files)
        base = self.commit_tree(repo, message)
        self.checkout(repo, base)
        return repo, base

    def test_clean_accepts_pristine_snapshot_without_side_effects(self):
        repo, base = self.snapshot()
        before = {
            str(path.relative_to(repo)): path.read_bytes()
            for path in repo.rglob("*")
            if path.is_file()
        }

        self.assertTrue(retention.clean(repo, base))
        self.assertTrue(retention.standalone(repo, base))

        after = {
            str(path.relative_to(repo)): path.read_bytes()
            for path in repo.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_invalid_inputs_return_false(self):
        repo, base = self.snapshot()
        for value in ("0" * 40, base.upper(), "HEAD", "", None):
            with self.subTest(base=value):
                self.assertFalse(retention.clean(repo, value))
                self.assertFalse(retention.standalone(repo, value))
        for value in (
            Path("relative"),
            self.base / "missing",
            self.base / ".." / self.base.name / repo.name,
            repo / "tracked.txt",
            None,
        ):
            with self.subTest(repo=value):
                self.assertFalse(retention.clean(value, base))
                self.assertFalse(retention.standalone(value, base))

    def test_clean_rejects_attached_or_wrong_head(self):
        repo = self.init_repo("attached")
        base = self.commit_tree(repo)
        branch = self.git(repo, "symbolic-ref", "HEAD").stdout.decode().strip()
        self.git(repo, "update-ref", branch, base)

        self.assertFalse(retention.clean(repo, base))
        self.assertFalse(retention.standalone(repo, base))

        other, base = self.snapshot("detached")
        child = self.commit_tree(other, parent=base)
        self.checkout(other, child)
        self.assertFalse(retention.clean(other, base))

    def test_clean_rejects_dirty_tracked_untracked_and_ignored(self):
        files = {".gitignore": "ignored.txt\n", "tracked.txt": "base\n"}
        for case in ("modified", "staged", "deleted", "untracked", "ignored"):
            repo, base = self.snapshot(case, files=files)
            tracked = repo / "tracked.txt"
            if case == "modified":
                tracked.write_text("changed\n")
            elif case == "staged":
                tracked.write_text("changed\n")
                self.git(repo, "add", "tracked.txt")
            elif case == "deleted":
                tracked.unlink()
            else:
                (repo / (case + ".txt")).write_text("keep\n")
            with self.subTest(case=case):
                self.assertFalse(retention.clean(repo, base))
                self.assertFalse(retention.standalone(repo, base))
                if case in ("untracked", "ignored"):
                    self.assertEqual(
                        (repo / (case + ".txt")).read_text(), "keep\n"
                    )

    def test_clean_rejects_stash_branches_tags_and_other_refs(self):
        refs = (
            "refs/stash",
            "refs/heads/extra",
            "refs/tags/v1",
            "refs/remotes/origin/main",
            "refs/notes/test",
            "refs/custom/test",
        )
        for index, ref in enumerate(refs):
            repo, base = self.snapshot("ref-%d" % index)
            self.git(repo, "update-ref", ref, base)
            with self.subTest(ref=ref):
                self.assertFalse(retention.clean(repo, base))
                self.assertFalse(retention.standalone(repo, base))

    def test_clean_rejects_extra_reflog_commits(self):
        repo, base = self.snapshot("head-log")
        other = self.commit_tree(repo, b"other\n", parent=base)
        self.checkout(repo, other)
        self.checkout(repo, base)
        self.assertFalse(retention.clean(repo, base))

        repo, base = self.snapshot("ref-log")
        other = self.commit_tree(repo, b"other\n", parent=base)
        log = repo / ".git" / "logs" / "refs" / "heads" / "gone"
        log.parent.mkdir(parents=True)
        log.write_text(
            "%s %s snapshot <snapshot@invalid> 0 +0000\tcommit\n"
            % ("0" * len(base), other)
        )
        self.assertFalse(retention.clean(repo, base))

    def test_clean_rejects_in_progress_operations_and_locks(self):
        markers = (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_LOG",
            "rebase-merge",
            "rebase-apply",
            "sequencer",
            "index.lock",
            "ORIG_HEAD",
        )
        for marker in markers:
            repo, base = self.snapshot("state-" + marker)
            path = repo / ".git" / marker
            if marker in ("rebase-merge", "rebase-apply", "sequencer"):
                path.mkdir()
            else:
                path.write_text("x\n")
            with self.subTest(marker=marker):
                self.assertFalse(retention.clean(repo, base))
                self.assertFalse(retention.standalone(repo, base))

    def test_standalone_rejects_symlink_and_linked_worktree(self):
        repo, base = self.snapshot("repo")
        link = self.base / "link"
        link.symlink_to(repo, target_is_directory=True)
        self.assertTrue(retention.clean(link, base))
        self.assertFalse(retention.standalone(link, base))

        linked = self.base / "linked"
        self.git(
            repo,
            "worktree",
            "add",
            "-q",
            "--detach",
            str(linked),
            base,
        )
        self.assertTrue(retention.clean(linked, base))
        self.assertFalse(retention.standalone(linked, base))
        self.assertTrue(retention.clean(repo, base))
        self.assertFalse(retention.standalone(repo, base))

        repo2, base2 = self.snapshot("symlink-git")
        moved = self.base / "moved.git"
        os.rename(repo2 / ".git", moved)
        (repo2 / ".git").symlink_to(moved, target_is_directory=True)
        self.assertFalse(retention.standalone(repo2, base2))

    def test_standalone_requires_root_snapshot_commit(self):
        repo, base = self.snapshot("normal", message=b"initial\n")
        self.assertTrue(retention.clean(repo, base))
        self.assertFalse(retention.standalone(repo, base))

        repo = self.init_repo("parented")
        parent = self.commit_tree(repo, b"parent\n")
        child = self.commit_tree(repo, b"snapshot\n", parent=parent)
        self.checkout(repo, child)
        self.assertTrue(retention.clean(repo, child))
        self.assertFalse(retention.standalone(repo, child))


if __name__ == "__main__":
    unittest.main()
