import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import isolate
import merge
import preserved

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


class PreservedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git(self.repo, "init", "-q")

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

    def commit(self, cwd=None, message="commit"):
        cwd = self.repo if cwd is None else cwd
        self.git(cwd, "add", "-A")
        self.git(cwd, *GIT_ID, "commit", "-q", "-m", message)
        return self.git(cwd, "rev-parse", "HEAD").stdout.decode().strip()

    def digest(self, patch):
        return hashlib.sha256(patch).hexdigest()

    def worktree(self, name="wt"):
        return self.base / name

    def make_preserved(self):
        (self.repo / "a.txt").write_text("old\n")
        (self.repo / "gone.txt").write_text("gone\n")
        (self.repo / "bin.dat").write_bytes(b"\x00old\xff")
        base = self.commit()
        wt = self.worktree()
        self.assertEqual(isolate.create(self.repo, wt), base)
        (wt / "a.txt").write_text("new\n")
        (wt / "gone.txt").unlink()
        (wt / "bin.dat").write_bytes(b"\x00new\xff")
        (wt / "new.txt").write_text("added\n")
        patch = isolate.diff(wt, base)
        merge.apply(self.repo, base, patch)
        commit = self.commit(message="preserved")
        return base, patch, commit

    def assert_prove_refused(self, *args):
        with self.assertRaises(ValueError):
            preserved.prove(*args)

    def test_prove_accepts_exact_binary_patch_and_leaves_repo(self):
        base, patch, commit = self.make_preserved()
        (self.repo / "local.txt").write_text("untracked\n")
        index_before = (self.repo / ".git" / "index").read_bytes()
        files_before = {
            p.name: p.read_bytes()
            for p in self.repo.iterdir()
            if p.name != ".git" and p.is_file()
        }

        self.assertTrue(preserved.prove(self.repo, base, patch, commit))

        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(
            {
                p.name: p.read_bytes()
                for p in self.repo.iterdir()
                if p.name != ".git" and p.is_file()
            },
            files_before,
        )
        self.assertTrue(
            self.git(self.repo, "rev-parse", "HEAD").stdout.decode().strip() == commit
        )

    def test_prove_rejects_bad_hashes_inputs_and_unrelated_patch(self):
        base, patch, commit = self.make_preserved()
        # Build a syntactically valid patch that produces a different tree.
        (self.repo / "a.txt").write_text("different\n")
        other = self.git(
            self.repo, "diff", "--binary", "--no-color"
        ).stdout
        self.git(self.repo, "checkout", "--", "a.txt")

        for bad in (base[:12], base.upper(), None, 123, "0" * 40):
            with self.subTest(base=bad):
                self.assert_prove_refused(self.repo, bad, patch, commit)
        for bad in (commit[:12], commit.upper(), None, 123, "0" * 40):
            with self.subTest(commit=bad):
                self.assert_prove_refused(self.repo, base, patch, bad)
        for bad in (patch.decode(), bytearray(patch), None):
            with self.subTest(patch=bad):
                self.assert_prove_refused(self.repo, base, bad, commit)
        self.assert_prove_refused(self.repo, base, other, commit)
        self.assert_prove_refused(self.repo, base, b"not a patch\n", commit)
        self.assert_prove_refused(self.repo, base, patch, base)
        self.assert_prove_refused(Path("relative"), base, patch, commit)
        self.assert_prove_refused(self.repo / "sub", base, patch, commit)

    def test_prove_rejects_commit_outside_head_and_non_ancestor_base(self):
        (self.repo / "a.txt").write_text("root\n")
        root = self.commit(self.repo, "root")
        dangling = self.git(
            self.repo,
            *GIT_ID,
            "commit-tree",
            root + "^{tree}",
            "-p",
            root,
            "-m",
            "dangling",
        ).stdout.decode().strip()
        self.assert_prove_refused(self.repo, root, b"", dangling)

        # Build a merge so a non-ancestor base and its commit are both in HEAD.
        (self.repo / "main.txt").write_text("main\n")
        base = self.commit(self.repo, "main")
        self.git(self.repo, "checkout", "-q", "-b", "side", root)
        (self.repo / "side.txt").write_text("side\n")
        side = self.commit(self.repo, "side")
        self.git(self.repo, "checkout", "-q", "-")
        self.git(self.repo, *GIT_ID, "merge", "-q", "--no-ff", "side")
        self.assert_prove_refused(self.repo, base, b"", side)

    def setup_matches(self, mutate=None, name="wt"):
        (self.repo / ".gitignore").write_text("*.log\n")
        (self.repo / "a.txt").write_text("base\n")
        (self.repo / "gone.txt").write_text("gone\n")
        base = self.commit()
        wt = self.worktree(name)
        self.assertEqual(isolate.create(self.repo, wt), base)
        (wt / "a.txt").write_text("changed\n")
        if mutate is not None:
            mutate(wt)
        patch = isolate.diff(wt, base)
        return base, wt, patch, self.digest(patch)

    def test_matches_accepts_changed_and_untracked_files_without_writing(self):
        def mutate(wt):
            (wt / "sub").mkdir()
            (wt / "sub" / "new.txt").write_text("new\n")
            (wt / "bin.dat").write_bytes(b"\x00\xfe\xff")
            (wt / "gone.txt").unlink()

        base, wt, patch, digest = self.setup_matches(mutate)
        index_path = Path(
            self.git(wt, "rev-parse", "--git-path", "index").stdout.decode().strip()
        )
        if not index_path.is_absolute():
            index_path = wt / index_path
        index_before = index_path.read_bytes()
        repo_index = (self.repo / ".git" / "index").read_bytes()
        snapshot = {
            str(p.relative_to(wt)): p.read_bytes()
            for p in wt.rglob("*")
            if p.is_file() and p.name != ".git"
        }

        self.assertTrue(preserved.matches(self.repo, wt, base, digest))

        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), repo_index)
        self.assertEqual(
            {
                str(p.relative_to(wt)): p.read_bytes()
                for p in wt.rglob("*")
                if p.is_file() and p.name != ".git"
            },
            snapshot,
        )
        self.assertTrue(patch)

    def test_matches_rejects_empty_patch_and_bad_arguments(self):
        (self.repo / "a.txt").write_text("base\n")
        base = self.commit()
        wt = self.worktree("clean")
        isolate.create(self.repo, wt)
        self.assertFalse(preserved.matches(self.repo, wt, base, self.digest(b"")))

        base, wt, patch, digest = self.setup_matches()
        self.assertTrue(preserved.matches(str(self.repo), str(wt), base, digest))
        for args in (
            (self.repo, wt, base[:12], digest),
            (self.repo, wt, base.upper(), digest),
            (self.repo, wt, base, digest[:12]),
            (self.repo, wt, base, digest.upper()),
            (self.repo, wt, base, None),
            (self.repo, wt, base, "z" * 64),
            (Path("relative"), wt, base, digest),
            (self.repo, Path("relative"), base, digest),
            (self.base / "missing", wt, base, digest),
            (self.repo, self.repo, base, digest),
        ):
            with self.subTest(args=args):
                self.assertFalse(preserved.matches(*args))

    def test_matches_rejects_ignored_nested_extra_and_staged(self):
        base, wt, patch, digest = self.setup_matches()
        self.assertTrue(preserved.matches(self.repo, wt, base, digest))

        ignored = wt / "ignored.log"
        ignored.write_text("secret\n")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        ignored.unlink()

        extra = wt / "extra.txt"
        extra.write_text("extra\n")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        extra.unlink()

        nested = wt / "nested"
        nested.mkdir()
        self.git(nested, "init", "-q")
        (nested / "x").write_text("x\n")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        self.git(wt, "clean", "-ffdq")
        (wt / "nested").mkdir()
        (wt / "nested" / ".git").mkdir()
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        (wt / "nested" / ".git").rmdir()
        (wt / "nested").rmdir()

        self.git(wt, "add", "a.txt")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        self.git(wt, "reset", "-q")
        self.assertTrue(preserved.matches(self.repo, wt, base, digest))

        (wt / "intent.txt").write_text("intent\n")
        intent_digest = self.digest(isolate.diff(wt, base))
        self.assertTrue(preserved.matches(self.repo, wt, base, intent_digest))
        self.git(wt, "add", "-N", "intent.txt")
        self.assertFalse(preserved.matches(self.repo, wt, base, intent_digest))

    def test_matches_rejects_binding_head_ref_changes_and_conflict(self):
        base, wt, patch, digest = self.setup_matches()

        other = self.base / "other"
        other.mkdir()
        self.git(other, "init", "-q")
        (other / "a.txt").write_text("base\n")
        self.commit(other, "other")
        self.assertFalse(preserved.matches(other, wt, base, digest))

        self.git(wt, "checkout", "-q", "-b", "branch")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))
        self.git(wt, "checkout", "-q", "--detach", base)
        self.assertTrue(preserved.matches(self.repo, wt, base, digest))

        (wt / "moved.txt").write_text("moved\n")
        self.git(wt, "add", "moved.txt")
        self.git(wt, *GIT_ID, "commit", "-q", "-m", "moved")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))

    def test_matches_rejects_conflict(self):
        (self.repo / "c.txt").write_text("root\n")
        root = self.commit()
        branch = self.git(
            self.repo, "branch", "--show-current"
        ).stdout.decode().strip()
        self.git(self.repo, "checkout", "-q", "-b", "side", root)
        (self.repo / "c.txt").write_text("side\n")
        self.commit(message="side")
        self.git(self.repo, "checkout", "-q", branch)
        (self.repo / "c.txt").write_text("main\n")
        base = self.commit(message="main")
        wt = self.worktree()
        isolate.create(self.repo, wt)
        result = self.git(
            wt, *GIT_ID, "merge", "--no-commit", "side", check=False
        )
        self.assertNotEqual(result.returncode, 0)
        digest = self.digest(b"nonempty")
        self.assertFalse(preserved.matches(self.repo, wt, base, digest))

    def test_matches_rejects_submodule(self):
        (self.repo / "a.txt").write_text("base\n")
        first = self.commit()
        self.git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000,%s,sub" % first,
        )
        self.git(self.repo, *GIT_ID, "commit", "-q", "-m", "submodule")
        base = self.git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()
        wt = self.worktree()
        self.git(
            self.repo, "worktree", "add", "-q", "--detach", str(wt), base
        )
        self.assertFalse(
            preserved.matches(self.repo, wt, base, self.digest(b"nonempty"))
        )


if __name__ == "__main__":
    unittest.main()
