import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import patch_cache as cache


class PatchCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "cache"
        self.meta = {"cwd": str(self.base / "repo"), "base": "a" * 40, "ids": ["b" * 32]}

    def test_store_and_load_private_roundtrip(self):
        token = cache.store(self.root, self.meta, b"\x00patch\xff")
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        entry = self.root / token
        self.assertEqual(stat.S_IMODE(entry.stat().st_mode), 0o600)
        self.assertEqual(cache.load(self.root, token, self.meta), b"\x00patch\xff")
        other = dict(self.meta, ids=["c" * 32])
        with self.assertRaises(ValueError):
            cache.load(self.root, token, other)
        with self.assertRaises(ValueError):
            cache.load(self.root, "not-a-token", self.meta)

    def test_missing_expired_and_corrupt_entries(self):
        token = cache.store(self.root, self.meta, b"data", now=1000)
        self.assertIsNone(cache.load(self.root, token, self.meta, now=1000 + cache.TTL + 1))
        self.assertFalse((self.root / token).exists())

        token = cache.store(self.root, self.meta, b"data", now=1000)
        entry = self.root / token
        data = bytearray(entry.read_bytes())
        data[-1] ^= 1
        entry.write_bytes(bytes(data))
        os.chmod(entry, 0o600)
        with self.assertRaises(ValueError):
            cache.load(self.root, token, self.meta, now=1000)

        self.assertIsNone(cache.load(self.root, "0" * 64, self.meta))

    def test_rejects_non_private_or_symlink_paths(self):
        self.root.mkdir()
        os.chmod(self.root, 0o755)
        with self.assertRaises(ValueError):
            cache.load(self.root, "0" * 64, self.meta)
        cache.store(self.root, self.meta, b"data")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)

        target = self.base / "outside"
        target.write_bytes(b"outside")
        token = "0" * 64
        (self.root / token).symlink_to(target)
        with self.assertRaises(ValueError):
            cache.load(self.root, token, self.meta)
        link = self.base / "link"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            cache.load(link, token, self.meta)

    def test_limits_evict_oldest_and_reject_oversized(self):
        with patch.object(cache, "MAX_ENTRIES", 2), patch.object(
            cache, "MAX_BYTES", 1024
        ):
            tokens = []
            for index in range(3):
                meta = dict(self.meta, ids=["%032x" % (index + 1)])
                tokens.append(cache.store(self.root, meta, b"x" * 10, now=100 + index))
                meta_used = meta
            self.assertEqual(
                sorted(p.name for p in self.root.iterdir()), sorted(tokens[1:])
            )
            self.assertEqual(cache.load(self.root, tokens[2], meta_used, now=102), b"x" * 10)
        with patch.object(cache, "MAX_PATCH", 16):
            with self.assertRaises(ValueError):
                cache.store(self.root, self.meta, b"x" * 17)

    def test_input_validation(self):
        for patch in ("text", bytearray(b"x")):
            with self.subTest(patch=patch):
                with self.assertRaises(ValueError):
                    cache.store(self.root, self.meta, patch)
        for meta in (None, {}, dict(self.meta, ids=[]), dict(self.meta, ids=["x"] * 5)):
            with self.subTest(meta=meta):
                with self.assertRaises(ValueError):
                    cache.store(self.root, meta, b"x")
        with self.assertRaises(ValueError):
            cache.store(Path("relative"), self.meta, b"x")
        with self.assertRaises(ValueError):
            cache.load(self.root, "0" * 64, self.meta, now=float("nan"))


if __name__ == "__main__":
    unittest.main()
