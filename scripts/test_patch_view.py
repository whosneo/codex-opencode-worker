import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import patch_view


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class PatchViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-q")

    def git(self, *args):
        result = subprocess.run(
            ["git", *args],
            cwd=str(self.repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def commit(self):
        self.git("add", "-A")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            "-m",
            "base",
        )
        return self.git("rev-parse", "HEAD").decode().strip()

    def make_patch(self, mutate):
        mutate()
        self.git("add", "-A")
        return self.git("diff", "--cached", "--binary", "--no-ext-diff", "--no-color")

    def test_parse_filter_render_special_paths_and_binary(self):
        lines = "".join("line %d\n" % number for number in range(1, 25))
        (self.repo / "file.txt").write_text(lines)
        (self.repo / "gone.txt").write_text("gone\n")
        (self.repo / "old name.txt").write_text("rename me\n")
        (self.repo / "weird \"quote\" \t 文件.txt").write_text("a\n")
        (self.repo / "line\nbreak.txt").write_text("a\n")
        (self.repo / "run.sh").write_text("echo ok\n")
        (self.repo / "bin.dat").write_bytes(b"\x00base\xff")
        (self.repo / "drop.txt").write_text("drop\n")
        self.commit()

        def mutate():
            content = ("line 1 changed\n" + "".join(
                "line %d\n" % number for number in range(2, 25)
            ))
            content = content.replace("line 20\n", "line 20 changed\n")
            (self.repo / "file.txt").write_text(content)
            os.rename(self.repo / "old name.txt", self.repo / "new name.txt")
            (self.repo / "weird \"quote\" \t 文件.txt").write_text("b\n")
            (self.repo / "line\nbreak.txt").write_text("b\n")
            os.chmod(self.repo / "run.sh", 0o755)
            (self.repo / "bin.dat").write_bytes(b"\x00changed\xff")
            (self.repo / "drop.txt").unlink()
            os.symlink("file.txt", self.repo / "link name")
            tool = self.repo / "newtool.sh"
            tool.write_text("#!/bin/sh\n")
            os.chmod(tool, 0o755)
            (self.repo / "added.bin").write_bytes(b"\x00\x01\x02")

        patch = self.make_patch(mutate)
        changes = patch_view.parse(patch)
        by_path = {change.path: change for change in changes}
        self.assertEqual(len(changes), len(by_path))

        text = by_path["file.txt"]
        self.assertEqual((text.status, text.binary), ("modified", False))
        self.assertEqual((text.additions, text.deletions), (2, 2))
        self.assertEqual(len(text.hunks), 2)
        self.assertIn("@@", text.hunks[0]["header"])

        binary = by_path["bin.dat"]
        self.assertTrue(binary.binary)
        self.assertEqual(binary.hunks, [])

        renamed = by_path["new name.txt"]
        self.assertEqual((renamed.status, renamed.old_path), ("renamed", "old name.txt"))

        weird = by_path["weird \"quote\" \t 文件.txt"]
        self.assertEqual(weird.status, "modified")
        self.assertIn("\n", by_path["line\nbreak.txt"].path)

        link = by_path["link name"]
        self.assertEqual((link.status, link.new_mode), ("added", "120000"))
        mode = by_path["run.sh"]
        self.assertEqual((mode.old_mode, mode.new_mode), ("100644", "100755"))
        self.assertEqual((mode.additions, mode.deletions), (0, 0))
        self.assertEqual(by_path["drop.txt"].status, "deleted")
        self.assertEqual(by_path["newtool.sh"].new_mode, "100755")
        self.assertTrue(by_path["added.bin"].binary)

        summary = patch_view.summary(changes)
        self.assertEqual(summary["file_count"], len(changes))
        self.assertEqual(
            summary["additions"], sum(change.additions for change in changes)
        )
        self.assertEqual(
            summary["deletions"], sum(change.deletions for change in changes)
        )
        self.assertEqual(summary["binary_files"], 2)
        risk_kinds = {(item["path"], item["kind"]) for item in summary["risks"]}
        self.assertIn(("bin.dat", "binary"), risk_kinds)
        self.assertIn(("added.bin", "binary"), risk_kinds)
        self.assertIn(("link name", "symlink"), risk_kinds)
        self.assertIn(("run.sh", "executable"), risk_kinds)
        self.assertIn(("newtool.sh", "executable"), risk_kinds)
        self.assertIn(("link name", "special-path"), risk_kinds)

        filtered = patch_view.details(changes, ["file.txt"])
        self.assertEqual([item["path"] for item in filtered], ["file.txt"])
        self.assertEqual(
            [item["path"] for item in patch_view.details(changes, ["old name.txt"])],
            ["new name.txt"],
        )
        self.assertEqual(patch_view.details(changes, ["file"]), [])
        small = patch_view.summary(changes, ["file.txt"])
        self.assertEqual((small["file_count"], small["additions"]), (1, 2))
        self.assertEqual((small["deletions"], small["binary_files"]), (2, 0))

        self.assertEqual(patch_view.render(patch), patch)
        rendered = patch_view.render(patch, files=["file.txt", "bin.dat"])
        self.assertIn(b"diff --git a/file.txt b/file.txt", rendered)
        self.assertIn(b"diff --git a/bin.dat b/bin.dat", rendered)
        self.assertNotIn(b"diff --git a/gone.txt", rendered)
        self.assertNotIn(b"diff --git a/old name.txt", rendered)
        selected = patch_view.render(
            patch, hunks=[{"path": "file.txt", "index": 1}]
        )
        self.assertIn(text.hunks[1]["header"].encode(), selected)
        self.assertNotIn(text.hunks[0]["header"].encode(), selected)
        self.assertIn(b"diff --git a/file.txt b/file.txt", selected)
        self.assertIn(b"diff --git a/link name b/link name", patch_view.render(
            patch, files=["link name"]
        ))

        for bad in (
            [{"path": "missing", "index": 0}],
            [{"path": "file.txt", "index": 2}],
            [{"path": "bin.dat", "index": 0}],
            [{"path": "file.txt", "index": True}],
        ):
            with self.subTest(hunks=bad):
                with self.assertRaises(ValueError):
                    patch_view.render(patch, hunks=bad)
        with self.assertRaises(ValueError):
            patch_view.render(
                patch,
                files=["gone.txt"],
                hunks=[{"path": "file.txt", "index": 0}],
            )
        with self.assertRaises(ValueError):
            patch_view.render(patch, hunks=[])

    def test_dependency_and_config_risks(self):
        data = (b"diff --git a/package.json b/package.json\n"
                b"--- a/package.json\n+++ b/package.json\n@@ -1 +1 @@\n-{}\n+{ }\n")
        risks = patch_view.risks(patch_view.parse(data))
        self.assertEqual({item["kind"] for item in risks}, {"dependency", "config"})

    def test_empty_patch_and_input_validation(self):
        self.assertEqual(patch_view.parse(b""), [])
        self.assertEqual(patch_view.render(b""), b"")
        self.assertEqual(patch_view.render(b"", files=["a"]), b"")
        self.assertEqual(
            patch_view.summary([]),
            {
                "file_count": 0,
                "additions": 0,
                "deletions": 0,
                "binary_files": 0,
                "risks": [],
            },
        )
        for bad in (None, "text", bytearray(b"diff --git a/a b/a\n")):
            with self.subTest(patch=bad):
                with self.assertRaises(ValueError):
                    patch_view.parse(bad)
        for bad in ([], "a", [""], ["a\x00b"], [1]):
            with self.subTest(files=bad):
                with self.assertRaises(ValueError):
                    patch_view.check_files(bad)
        for bad in ([], "a", [{"path": "a"}], [{"path": "a", "index": 0, "x": 1}],
                    [{"path": "", "index": 0}]):
            with self.subTest(hunks=bad):
                with self.assertRaises(ValueError):
                    patch_view.check_hunks(bad)


if __name__ == "__main__":
    unittest.main()
