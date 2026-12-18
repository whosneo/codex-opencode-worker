import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import source_cache


class SourceCacheTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.parent = self.base / "sources"
        self.parent.mkdir()
        self.key = "0123456789abcdef" * 4
        self.repo = self.snapshot("snapshot-one")
        self.other = self.snapshot("snapshot-two")

    def snapshot(self, name, parent=None):
        path = (parent or self.parent) / name
        path.mkdir()
        return path

    def pointer(self, key=None):
        return source_cache._pointer(self.parent, key or self.key)

    def test_round_trip_update_and_key_isolation(self):
        self.assertIsNone(source_cache.previous(self.parent, self.key))

        source_cache.remember(self.parent, self.key, self.repo)
        self.assertEqual(source_cache.previous(self.parent, self.key), self.repo)

        second = "f" * 64
        self.assertIsNone(source_cache.previous(self.parent, second))
        source_cache.remember(self.parent, second, self.other)
        self.assertEqual(source_cache.previous(self.parent, second), self.other)
        self.assertEqual(source_cache.previous(self.parent, self.key), self.repo)

        source_cache.remember(self.parent, self.key, self.other)
        self.assertEqual(source_cache.previous(self.parent, self.key), self.other)
        self.assertTrue(self.repo.is_dir())
        leftovers = [p.name for p in self.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_missing_and_invalid_inputs(self):
        invalid_keys = [
            "",
            "a" * 63,
            "a" * 65,
            "A" * 64,
            "g" * 64,
            "../" + "a" * 61,
            "a" * 63 + "/",
            None,
            42,
        ]
        for key in invalid_keys:
            with self.subTest(key=key):
                self.assertIsNone(source_cache.previous(self.parent, key))
                with self.assertRaises(ValueError):
                    source_cache.remember(self.parent, key, self.repo)

        (self.parent / "sub").mkdir()
        outside = self.snapshot("snapshot-outside", self.base)
        nested = self.snapshot("snapshot-nested", self.parent / "sub")
        wrong = self.snapshot("other-name")
        regular = self.parent / "snapshot-file"
        regular.write_text("x")
        for repo in (
            outside,
            self.parent / "sub" / "snapshot-nested",
            nested,
            wrong,
            regular,
            self.parent / "snapshot-missing",
            self.parent / ".." / self.parent.name / "snapshot-one",
            Path("snapshot-one"),
            self.parent / "snapshot-one" / ".." / "snapshot-one",
            None,
        ):
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    source_cache.remember(self.parent, self.key, repo)
        self.assertIsNone(source_cache.previous(self.parent, self.key))

        for parent in (
            self.base / "missing",
            self.base / "file",
            Path("relative"),
            None,
        ):
            if isinstance(parent, Path) and parent.name == "file":
                parent.write_text("x")
            with self.subTest(parent=parent):
                self.assertIsNone(source_cache.previous(parent, self.key))
                with self.assertRaises(ValueError):
                    source_cache.remember(parent, self.key, self.repo)

    def test_rejects_symlinks_and_stale_pointers(self):
        real_parent = self.base / "real-sources"
        real_parent.mkdir()
        linked_parent = self.base / "linked-sources"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        self.assertIsNone(source_cache.previous(linked_parent, self.key))
        with self.assertRaises(ValueError):
            source_cache.remember(linked_parent, self.key, self.repo)

        linked_repo = self.parent / "snapshot-link"
        linked_repo.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(ValueError):
            source_cache.remember(self.parent, self.key, linked_repo)
        self.assertIsNone(source_cache.previous(self.parent, self.key))

        source_cache.remember(self.parent, self.key, self.repo)
        self.repo.rmdir()
        self.assertIsNone(source_cache.previous(self.parent, self.key))

        self.repo.symlink_to(self.other, target_is_directory=True)
        self.assertIsNone(source_cache.previous(self.parent, self.key))

        self.repo.unlink()
        self.repo.write_text("not a directory")
        self.assertIsNone(source_cache.previous(self.parent, self.key))

    def test_rejects_corrupt_or_symlinked_pointer(self):
        source_cache.remember(self.parent, self.key, self.repo)
        pointer = self.pointer()
        bad_contents = [
            b"",
            b"../" + self.other.name.encode(),
            str(self.other).encode(),
            b"snapshot-missing",
            b"snapshot-a/b",
            b"other-name",
            b"snapshot-two\n",
            b"\xffsnapshot-one",
            b"x" * 256,
        ]
        for data in bad_contents:
            with self.subTest(data=data):
                pointer.write_bytes(data)
                self.assertIsNone(source_cache.previous(self.parent, self.key))

        pointer.unlink()
        pointer.symlink_to(self.pointer("f" * 64))
        self.assertIsNone(source_cache.previous(self.parent, self.key))
        with self.assertRaises(ValueError):
            source_cache.remember(self.parent, self.key, self.repo)
        pointer.unlink()
        with self.assertRaises(FileNotFoundError):
            pointer.resolve(strict=True)

        target = self.base / "target"
        target.write_text(self.other.name)
        pointer.symlink_to(target)
        self.assertIsNone(source_cache.previous(self.parent, self.key))
        with self.assertRaises(ValueError):
            source_cache.remember(self.parent, self.key, self.repo)

    def test_failed_replace_keeps_old_pointer_and_cleans_temp(self):
        source_cache.remember(self.parent, self.key, self.repo)
        before = self.pointer().read_bytes()
        with patch.object(source_cache.os, "replace", side_effect=OSError("fail")):
            with self.assertRaises(OSError):
                source_cache.remember(self.parent, self.key, self.other)
        self.assertEqual(self.pointer().read_bytes(), before)
        self.assertEqual(source_cache.previous(self.parent, self.key), self.repo)
        leftovers = [p.name for p in self.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
