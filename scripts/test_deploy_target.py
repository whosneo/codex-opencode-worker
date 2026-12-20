import base64
import fcntl
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import deploy_target


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def old_file(data, mode=420):
    return {"sha256": sha256(data), "mode": mode}


def new_file(data, mode=420):
    return {
        "data": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data),
        "mode": mode,
    }


def make_request(target, base, files, action="plan", verify=None, revision="a" * 40):
    return {
        "action": action,
        "target": str(target),
        "base": base,
        "files": files,
        "revision": revision,
        "verify": [] if verify is None else verify,
    }


class DeployTargetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.state = self.base / "state"
        self.state.mkdir()
        self.target = self.base / "project"
        self.target.mkdir()
        self.root_patch = patch.object(deploy_target, "ROOT", self.state)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def write(self, rel, data, mode=420):
        path = self.target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(str(path), mode)
        return path

    def mode(self, path):
        return stat.S_IMODE(os.lstat(str(path)).st_mode)

    def test_plan_is_read_only_and_reports_changes(self):
        self.write("a.txt", b"old-a")
        self.write("old.txt", b"old-removed")
        self.write("tool.sh", b"same", 493)
        self.write("notes.txt", b"untracked")
        self.write(".git/config", b"git-data")
        base = {
            "a.txt": old_file(b"old-a"),
            "old.txt": old_file(b"old-removed"),
            "tool.sh": old_file(b"same", 493),
        }
        files = {
            "a.txt": new_file(b"new-a"),
            "tool.sh": new_file(b"same", 420),
            "new/sub.txt": new_file(b"added", 493),
        }
        marker = self.target / "verify-ran"
        verify = [[sys.executable, "-c", "open('verify-ran', 'w').write('x')"]]
        before = sorted(p.name for p in self.base.iterdir())
        result = deploy_target.handle(
            make_request(self.target, base, files, verify=verify)
        )
        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["changed"], ["a.txt", "new/sub.txt", "tool.sh"])
        self.assertEqual(result["removed"], ["old.txt"])
        self.assertEqual(result["revision"], "a" * 40)
        self.assertIsNone(result["backup"])
        self.assertEqual(result["verification"], [])
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual(self.mode(self.target / "a.txt"), 420)
        self.assertEqual((self.target / "old.txt").read_bytes(), b"old-removed")
        self.assertEqual(self.mode(self.target / "tool.sh"), 493)
        self.assertFalse((self.target / "new").exists())
        self.assertFalse(marker.exists())
        self.assertEqual((self.target / "notes.txt").read_bytes(), b"untracked")
        self.assertEqual((self.target / ".git/config").read_bytes(), b"git-data")
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), before)

    def test_apply_replaces_backs_up_verifies_and_is_idempotent(self):
        self.write("a.txt", b"old-a")
        self.write("old.txt", b"old-removed")
        self.write("tool.sh", b"same", 493)
        self.write("notes.txt", b"untracked")
        self.write(".git/config", b"git-data")
        base = {
            "a.txt": old_file(b"old-a"),
            "old.txt": old_file(b"old-removed"),
            "tool.sh": old_file(b"same", 493),
        }
        files = {
            "a.txt": new_file(b"new-a"),
            "tool.sh": new_file(b"same", 420),
            "new/sub.txt": new_file(b"added", 493),
        }
        check = [sys.executable, "-c",
                 "import pathlib; assert pathlib.Path('a.txt').read_bytes() == b'new-a'; "
                 "pathlib.Path('verified.txt').write_bytes(pathlib.Path.cwd().as_posix().encode())"]
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=[check])
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["changed"], ["a.txt", "new/sub.txt", "tool.sh"])
        self.assertEqual(result["removed"], ["old.txt"])
        self.assertEqual(result["verification"], [{"argv": check, "returncode": 0}])
        self.assertEqual((self.target / "a.txt").read_bytes(), b"new-a")
        self.assertEqual(self.mode(self.target / "a.txt"), 420)
        self.assertFalse((self.target / "old.txt").exists())
        self.assertEqual((self.target / "new/sub.txt").read_bytes(), b"added")
        self.assertEqual(self.mode(self.target / "new/sub.txt"), 493)
        self.assertEqual(self.mode(self.target / "tool.sh"), 420)
        self.assertEqual(
            Path((self.target / "verified.txt").read_text()), self.target.resolve()
        )
        self.assertEqual((self.target / "notes.txt").read_bytes(), b"untracked")
        self.assertEqual((self.target / ".git/config").read_bytes(), b"git-data")
        backup = Path(result["backup"])
        self.assertTrue(backup.is_dir())
        self.assertEqual(backup.parent, self.target.parent)
        self.assertEqual((backup / "a.txt").read_bytes(), b"old-a")
        self.assertEqual(self.mode(backup / "a.txt"), 420)
        self.assertEqual((backup / "old.txt").read_bytes(), b"old-removed")
        self.assertEqual((backup / "tool.sh").read_bytes(), b"same")
        self.assertEqual(self.mode(backup / "tool.sh"), 493)
        self.assertFalse((backup / "notes.txt").exists())
        again = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=[check])
        )
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["changed"], [])
        self.assertEqual(again["removed"], [])
        self.assertIsNone(again["backup"])
        self.assertEqual(again["verification"], [{"argv": check, "returncode": 0}])
        (self.target / "verified.txt").unlink()
        planned_again = deploy_target.handle(
            make_request(self.target, base, files, verify=[check])
        )
        self.assertEqual(planned_again["status"], "unchanged")
        self.assertEqual(planned_again["verification"], [])
        self.assertFalse((self.target / "verified.txt").exists())

    def test_unchanged_apply_runs_verify_and_reports_failure(self):
        self.write("a.txt", b"same")
        base = {"a.txt": old_file(b"same")}
        files = {"a.txt": new_file(b"same")}
        marker = [sys.executable, "-c", "open('ran', 'w').write('x')"]
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=[marker])
        )
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["removed"], [])
        self.assertIsNone(result["backup"])
        self.assertEqual(result["verification"], [{"argv": marker, "returncode": 0}])
        self.assertEqual((self.target / "ran").read_text(), "x")

        failing = [
            [sys.executable, "-c", "raise SystemExit(0)"],
            [sys.executable, "-c", "raise SystemExit(9)"],
        ]
        failed = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=failing)
        )
        self.assertIn("Verification failed", failed["error"])
        self.assertNotIn("backup", failed)
        self.assertNotIn("rolled_back", failed)
        self.assertEqual((self.target / "a.txt").read_bytes(), b"same")
        planned = deploy_target.handle(
            make_request(self.target, base, files, verify=failing)
        )
        self.assertEqual(planned["status"], "unchanged")
        self.assertEqual(planned["verification"], [])

    def test_group_execute_does_not_change_git_mode(self):
        self.write("a.txt", b"old", 0o610)
        result = deploy_target.handle(make_request(
            self.target, {"a.txt": old_file(b"old")},
            {"a.txt": new_file(b"new")}, action="apply"))
        self.assertEqual(result["status"], "applied")
        self.assertEqual((self.target / "a.txt").read_bytes(), b"new")
        self.assertEqual(self.mode(self.target / "a.txt"), 0o610)

    def test_drift_and_mode_mismatch_are_rejected(self):
        self.write("a.txt", b"old-a")
        self.write("b.txt", b"old-b", 493)
        base = {"a.txt": old_file(b"old-a"), "b.txt": old_file(b"old-b", 493)}
        files = {"a.txt": new_file(b"new-a"), "b.txt": new_file(b"new-b", 493)}
        for rel, data, mode in (
            ("a.txt", b"drifted", 420),
            ("a.txt", b"old-a", 493),
            ("a.txt", b"new-a", 493),
            ("b.txt", b"old-b", 420),
        ):
            with self.subTest(rel=rel, data=data, mode=mode):
                self.write("a.txt", b"old-a")
                self.write("b.txt", b"old-b", 493)
                self.write(rel, data, mode)
                result = deploy_target.handle(
                    make_request(self.target, base, files, action="apply")
                )
                self.assertIn("error", result)
                self.assertNotIn("backup", result)
                self.assertEqual((self.target / "a.txt").read_bytes(),
                                 data if rel == "a.txt" else b"old-a")
                self.assertEqual((self.target / "b.txt").read_bytes(),
                                 data if rel == "b.txt" else b"old-b")

        self.write("a.txt", b"old-a")
        self.write("b.txt", b"drifted")
        result = deploy_target.handle(make_request(self.target, base, {}))
        self.assertIn("error", result)
        self.assertEqual((self.target / "b.txt").read_bytes(), b"drifted")

    def test_new_path_conflict_and_matching_new_path(self):
        self.write("keep.txt", b"old-keep")
        self.write("added.txt", b"different")
        base = {"keep.txt": old_file(b"old-keep")}
        files = {
            "keep.txt": new_file(b"new-keep"),
            "added.txt": new_file(b"new-version"),
        }
        for action in ("plan", "apply"):
            result = deploy_target.handle(
                make_request(self.target, base, files, action=action)
            )
            self.assertIn("error", result)
            self.assertEqual((self.target / "keep.txt").read_bytes(), b"old-keep")
            self.assertEqual((self.target / "added.txt").read_bytes(), b"different")
        self.write("added.txt", b"new-version")
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["changed"], ["keep.txt"])
        self.assertEqual((self.target / "added.txt").read_bytes(), b"new-version")

        self.write("keep.txt", b"new-keep")
        result = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(result["status"], "unchanged")

    def test_controlled_deletion_preserves_untracked_files(self):
        self.write("old.txt", b"base-old")
        self.write("sub/old.txt", b"nested-old")
        self.write("sub/keep.txt", b"nested-untracked")
        self.write("extra.txt", b"untracked")
        self.write(".git/HEAD", b"ref")
        base = {
            "old.txt": old_file(b"base-old"),
            "sub/old.txt": old_file(b"nested-old"),
        }
        result = deploy_target.handle(
            make_request(self.target, base, {}, action="apply")
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["removed"], ["old.txt", "sub/old.txt"])
        self.assertFalse((self.target / "old.txt").exists())
        self.assertFalse((self.target / "sub/old.txt").exists())
        self.assertEqual((self.target / "sub/keep.txt").read_bytes(),
                         b"nested-untracked")
        self.assertEqual((self.target / "extra.txt").read_bytes(), b"untracked")
        self.assertEqual((self.target / ".git/HEAD").read_bytes(), b"ref")

    def test_mode_only_update_and_mode_drift(self):
        self.write("script.sh", b"body", 420)
        base = {"script.sh": old_file(b"body", 420)}
        files = {"script.sh": new_file(b"body", 493)}
        result = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(result["changed"], ["script.sh"])
        applied = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(self.mode(self.target / "script.sh"), 493)
        self.assertEqual(
            self.mode(Path(applied["backup"]) / "script.sh"), 420
        )
        self.write("script.sh", b"body", 0o700)
        unchanged = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(self.mode(self.target / "script.sh"), 0o700)
        self.write("script.sh", b"body", 0o600)
        replanned = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(replanned["status"], "planned")
        self.assertEqual((self.target / "script.sh").stat().st_mode & 0o777, 0o600)

    def test_existing_0600_content_update_and_rollback(self):
        self.write("a.txt", b"old-a", 0o600)
        base = {"a.txt": old_file(b"old-a", 420)}
        files = {"a.txt": new_file(b"new-a", 420)}
        planned = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(planned["status"], "planned")
        applied = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual((self.target / "a.txt").read_bytes(), b"new-a")
        self.assertEqual(self.mode(self.target / "a.txt"), 0o600)
        self.assertEqual(
            self.mode(Path(applied["backup"]) / "a.txt"), 0o600
        )

        self.write("a.txt", b"old-a", 0o600)
        verify = [[sys.executable, "-c", "raise SystemExit(1)"]]
        failed = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=verify)
        )
        self.assertIn("error", failed)
        self.assertIs(failed["rolled_back"], True)
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual(self.mode(self.target / "a.txt"), 0o600)
        self.assertEqual(self.mode(Path(failed["backup"]) / "a.txt"), 0o600)

        self.write("a.txt", b"new-a", 0o600)
        unchanged = deploy_target.handle(make_request(self.target, base, files))
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(self.mode(self.target / "a.txt"), 0o600)

    def test_existing_0700_content_update_preserves_mode(self):
        self.write("tool.sh", b"old", 0o700)
        base = {"tool.sh": old_file(b"old", 493)}
        files = {"tool.sh": new_file(b"new", 493)}
        applied = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual((self.target / "tool.sh").read_bytes(), b"new")
        self.assertEqual(self.mode(self.target / "tool.sh"), 0o700)
        self.assertEqual(
            self.mode(Path(applied["backup"]) / "tool.sh"), 0o700
        )

    def test_execute_bit_add_and_remove_preserves_rw(self):
        cases = [
            (0o600, 420, 493, 0o700),
            (0o640, 420, 493, 0o750),
            (0o750, 493, 420, 0o640),
        ]
        for old_mode, old_git, new_git, expected in cases:
            with self.subTest(old_mode=old_mode, new_git=new_git):
                self.write("file.bin", b"old", old_mode)
                base = {"file.bin": old_file(b"old", old_git)}
                files = {"file.bin": new_file(b"new", new_git)}
                applied = deploy_target.handle(
                    make_request(self.target, base, files, action="apply")
                )
                self.assertEqual(applied["status"], "applied")
                self.assertEqual((self.target / "file.bin").read_bytes(), b"new")
                self.assertEqual(self.mode(self.target / "file.bin"), expected)
                self.assertEqual(
                    self.mode(Path(applied["backup"]) / "file.bin"), old_mode
                )

    def test_special_mode_bits_are_rejected(self):
        base = {"a.txt": old_file(b"old", 420)}
        files = {"a.txt": new_file(b"new", 420)}
        for special in (0o4000, 0o2000, 0o1000):
            mode = special | 0o600
            for action in ("plan", "apply"):
                with self.subTest(special=special, action=action):
                    self.write("a.txt", b"old", mode)
                    result = deploy_target.handle(
                        make_request(
                            self.target, base, files, action=action
                        )
                    )
                    self.assertIn("special", result["error"])
                    self.assertNotIn("backup", result)
                    self.assertEqual(
                        (self.target / "a.txt").read_bytes(), b"old"
                    )
                    self.assertEqual(self.mode(self.target / "a.txt"), mode)

    def test_true_execute_drift_is_rejected(self):
        self.write("a.txt", b"old-a")
        self.write("b.txt", b"old-b", 493)
        base = {"a.txt": old_file(b"old-a", 420),
                "b.txt": old_file(b"old-b", 493)}
        files = {"a.txt": new_file(b"new-a", 420),
                 "b.txt": new_file(b"new-b", 493)}
        for rel, data, mode in (
            ("a.txt", b"old-a", 493),
            ("a.txt", b"new-a", 493),
            ("b.txt", b"old-b", 420),
        ):
            with self.subTest(rel=rel, data=data, mode=mode):
                self.write("a.txt", b"old-a")
                self.write("b.txt", b"old-b", 493)
                self.write(rel, data, mode)
                result = deploy_target.handle(
                    make_request(self.target, base, files, action="apply")
                )
                self.assertIn("drift", result["error"])
                self.assertNotIn("backup", result)
                self.assertEqual((self.target / rel).read_bytes(), data)
                self.assertEqual(self.mode(self.target / rel), mode)

    def test_symlink_parent_and_final_paths_are_rejected(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "file.txt").write_bytes(b"old")
        os.chmod(str(outside / "file.txt"), 420)
        os.symlink(str(outside), str(self.target / "link"))
        base = {"link/file.txt": old_file(b"old")}
        files = {"link/file.txt": new_file(b"new")}
        for action in ("plan", "apply"):
            result = deploy_target.handle(
                make_request(self.target, base, files, action=action)
            )
            self.assertIn("error", result)
            self.assertEqual((outside / "file.txt").read_bytes(), b"old")

        (self.target / "link").unlink()
        (outside / "plain.txt").write_bytes(b"old")
        os.chmod(str(outside / "plain.txt"), 420)
        os.symlink(str(outside / "plain.txt"), str(self.target / "plain.txt"))
        base = {"plain.txt": old_file(b"old")}
        files = {"plain.txt": new_file(b"new")}
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertIn("error", result)
        self.assertEqual((outside / "plain.txt").read_bytes(), b"old")

    def test_verification_failure_rolls_back_and_keeps_backup(self):
        self.write("a.txt", b"old-a")
        self.write("old.txt", b"old-removed")
        self.write("script.sh", b"old-script", 493)
        self.write("keep.txt", b"keep")
        base = {
            "a.txt": old_file(b"old-a"),
            "old.txt": old_file(b"old-removed"),
            "script.sh": old_file(b"old-script", 493),
        }
        files = {
            "a.txt": new_file(b"new-a"),
            "script.sh": new_file(b"new-script", 420),
            "new/deep/added.txt": new_file(b"added"),
        }
        verify = [
            [sys.executable, "-c", "print('secret-output'); raise SystemExit(7)"],
            [sys.executable, "-c", "raise SystemExit(0)"],
        ]
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=verify)
        )
        self.assertIn("error", result)
        self.assertNotIn("secret-output", json.dumps(result))
        self.assertTrue(result["rolled_back"])
        backup = Path(result["backup"])
        self.assertTrue(backup.is_dir())
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual(self.mode(self.target / "a.txt"), 420)
        self.assertEqual((self.target / "old.txt").read_bytes(), b"old-removed")
        self.assertEqual((self.target / "script.sh").read_bytes(), b"old-script")
        self.assertEqual(self.mode(self.target / "script.sh"), 493)
        self.assertFalse((self.target / "new").exists())
        self.assertEqual((self.target / "keep.txt").read_bytes(), b"keep")
        self.assertEqual((backup / "a.txt").read_bytes(), b"old-a")
        self.assertEqual((backup / "old.txt").read_bytes(), b"old-removed")
        self.assertEqual((backup / "script.sh").read_bytes(), b"old-script")

    def test_user_edit_before_write_or_delete_stops_deployment(self):
        for change, expected_b in (
            ("delete", None),
            ("chmod", b"old-b"),
            ("chmod_rw", b"old-b"),
            ("write", b"user-b"),
        ):
            with self.subTest(change=change):
                self.write("a.txt", b"old-a")
                self.write("b.txt", b"old-b", 420)
                self.write("gone.txt", b"old-gone")
                base = {
                    "a.txt": old_file(b"old-a"),
                    "b.txt": old_file(b"old-b"),
                    "gone.txt": old_file(b"old-gone"),
                }
                files = {
                    "a.txt": new_file(b"new-a"),
                    "b.txt": new_file(b"new-b"),
                }
                original = deploy_target._write_atomic
                first = [True]

                def edit_before_write(path, data, mode):
                    if first[0]:
                        first[0] = False
                        target_path = self.target / "b.txt"
                        if change == "delete":
                            target_path.unlink()
                        elif change == "chmod":
                            os.chmod(str(target_path), 493)
                        elif change == "chmod_rw":
                            os.chmod(str(target_path), 0o600)
                        else:
                            target_path.write_bytes(b"user-b")
                        gone = self.target / "gone.txt"
                        if change == "write":
                            gone.write_bytes(b"user-gone")
                    return original(path, data, mode)

                with patch.object(
                    deploy_target, "_write_atomic", side_effect=edit_before_write
                ):
                    result = deploy_target.handle(
                        make_request(self.target, base, files, action="apply")
                    )
                self.assertIn("Target changed during deployment", result["error"])
                self.assertTrue(result["rolled_back"])
                self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
                if change == "delete":
                    self.assertFalse((self.target / "b.txt").exists())
                    self.assertEqual(
                        (self.target / "gone.txt").read_bytes(), b"old-gone"
                    )
                elif change in ("chmod", "chmod_rw"):
                    self.assertEqual(
                        (self.target / "b.txt").read_bytes(), b"old-b"
                    )
                    self.assertEqual(
                        self.mode(self.target / "b.txt"),
                        493 if change == "chmod" else 0o600,
                    )
                    self.assertEqual(
                        (self.target / "gone.txt").read_bytes(), b"old-gone"
                    )
                else:
                    self.assertEqual(
                        (self.target / "b.txt").read_bytes(), b"user-b"
                    )
                    self.assertEqual(
                        (self.target / "gone.txt").read_bytes(), b"user-gone"
                    )
                self.assertTrue(Path(result["backup"]).is_dir())

    def test_user_edit_before_delete_stops_deployment(self):
        self.write("a.txt", b"old-a")
        self.write("gone.txt", b"old-gone")
        base = {
            "a.txt": old_file(b"old-a"),
            "gone.txt": old_file(b"old-gone"),
        }
        files = {"a.txt": new_file(b"new-a")}
        original = deploy_target._write_atomic
        edited = [False]

        def edit_gone(path, data, mode):
            if not edited[0]:
                edited[0] = True
                (self.target / "gone.txt").write_bytes(b"user-gone")
            return original(path, data, mode)

        with patch.object(
            deploy_target, "_write_atomic", side_effect=edit_gone
        ):
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply")
            )
        self.assertIn("Target changed during deployment", result["error"])
        self.assertTrue(result["rolled_back"])
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual((self.target / "gone.txt").read_bytes(), b"user-gone")

    def test_rollback_preserves_user_edit_after_write_and_recreation(self):
        self.write("a.txt", b"old-a")
        self.write("gone.txt", b"old-gone")
        base = {
            "a.txt": old_file(b"old-a"),
            "gone.txt": old_file(b"old-gone"),
        }
        files = {
            "a.txt": new_file(b"new-a"),
            "added.txt": new_file(b"new-added"),
        }
        verify = [[
            sys.executable,
            "-c",
            "import pathlib; pathlib.Path('a.txt').write_text('user-a'); "
            "pathlib.Path('gone.txt').write_text('user-recreated'); "
            "raise SystemExit(1)",
        ]]
        result = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=verify)
        )
        self.assertIn("Verification failed", result["error"])
        self.assertIs(result["rolled_back"], False)
        self.assertTrue(Path(result["backup"]).is_dir())
        self.assertEqual((self.target / "a.txt").read_text(), "user-a")
        self.assertEqual(
            (self.target / "gone.txt").read_text(), "user-recreated"
        )
        self.assertFalse((self.target / "added.txt").exists())

    def test_rollback_failure_reports_false_and_restores_others(self):
        self.write("a.txt", b"old-a")
        self.write("b.txt", b"old-b")
        base = {"a.txt": old_file(b"old-a"), "b.txt": old_file(b"old-b")}
        files = {"a.txt": new_file(b"new-a"), "b.txt": new_file(b"new-b")}
        verify = [[sys.executable, "-c", "raise SystemExit(1)"]]
        original = deploy_target._read_file

        def fail_a(path):
            if Path(path).name == "a.txt":
                raise OSError("simulated read failure")
            return original(path)

        with patch.object(deploy_target, "_read_file", side_effect=fail_a):
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply", verify=verify)
            )
        self.assertIn("Verification failed", result["error"])
        self.assertIs(result["rolled_back"], False)
        self.assertEqual((self.target / "a.txt").read_bytes(), b"new-a")
        self.assertEqual((self.target / "b.txt").read_bytes(), b"old-b")
        self.assertTrue(Path(result["backup"]).is_dir())

    def test_write_failure_mid_apply_rolls_back_previous_writes(self):
        self.write("a.txt", b"old-a")
        self.write("b.txt", b"old-b")
        base = {"a.txt": old_file(b"old-a"), "b.txt": old_file(b"old-b")}
        files = {"a.txt": new_file(b"new-a"), "b.txt": new_file(b"new-b")}
        original = deploy_target._write_atomic
        calls = [0]

        def fail_second(path, data, mode):
            calls[0] += 1
            if calls[0] == 2:
                raise deploy_target._Failure("Write failed")
            return original(path, data, mode)

        with patch.object(deploy_target, "_write_atomic", side_effect=fail_second):
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply")
            )
        self.assertIn("Write failed", result["error"])
        self.assertIs(result["rolled_back"], True)
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual((self.target / "b.txt").read_bytes(), b"old-b")
        self.assertTrue(Path(result["backup"]).is_dir())

    def test_backup_failure_leaves_target_untouched(self):
        self.write("a.txt", b"old-a")
        self.write("b.txt", b"old-b")
        base = {"a.txt": old_file(b"old-a"), "b.txt": old_file(b"old-b")}
        files = {"a.txt": new_file(b"new-a"), "b.txt": new_file(b"new-b")}
        original = deploy_target._backup_file
        calls = [0]

        def fail_second(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise deploy_target._Failure("Backup failed")
            return original(*args, **kwargs)

        with patch.object(deploy_target, "_backup_file", side_effect=fail_second):
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply")
            )
        self.assertIn("Backup failed", result["error"])
        self.assertIs(result["rolled_back"], True)
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old-a")
        self.assertEqual((self.target / "b.txt").read_bytes(), b"old-b")
        self.assertTrue(Path(result["backup"]).is_dir())

    def test_verification_timeout_rolls_back(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        verify = [[sys.executable, "-c", "import time; time.sleep(30)"]]
        started = time.monotonic()
        with patch.object(deploy_target, "VERIFY_TIMEOUT", 0.2):
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply", verify=verify)
            )
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("error", result)
        self.assertTrue(result["rolled_back"])
        self.assertEqual((self.target / "a.txt").read_bytes(), b"old")

    def test_target_lock_blocks_concurrent_apply_but_not_plan(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        fd = os.open(str(self.target), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            planned = deploy_target.handle(
                make_request(self.target, base, files)
            )
            self.assertEqual(planned["status"], "planned")
            blocked = deploy_target.handle(
                make_request(self.target, base, files, action="apply")
            )
            self.assertIn("Another deployment is in progress", blocked["error"])
            self.assertEqual((self.target / "a.txt").read_bytes(), b"old")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        applied = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual((self.target / "a.txt").read_bytes(), b"new")

        self.write("a.txt", b"old")
        verify = [[sys.executable, "-c", "raise SystemExit(1)"]]
        failed = deploy_target.handle(
            make_request(self.target, base, files, action="apply", verify=verify)
        )
        self.assertTrue(failed["rolled_back"])
        fd = os.open(str(self.target), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_active_task_lock_blocks_and_stale_lock_does_not(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        stale = self.state / ("f" * 64 + ".lock")
        stale.write_text("999999")
        first = deploy_target.handle(
            make_request(self.target, base, files, action="apply")
        )
        self.assertEqual(first["status"], "applied")

        self.write("a.txt", b"old")
        active = self.state / ("e" * 64 + ".lock")
        with active.open("w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            planned = deploy_target.handle(
                make_request(self.target, base, files)
            )
            self.assertEqual(planned["status"], "planned")
            result = deploy_target.handle(
                make_request(self.target, base, files, action="apply")
            )
            self.assertIn("error", result)
            self.assertEqual((self.target / "a.txt").read_bytes(), b"old")
        self.assertEqual(stale.read_text(), "999999")

    def test_request_and_target_validation(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        self.assertIn("error", deploy_target.handle(
            make_request(self.base / "missing", base, files)
        ))
        self.assertIn("error", deploy_target.handle(
            make_request("/", base, files)
        ))
        for bad_path in ("/etc/passwd", "../outside", "a/../b", ".git/config",
                         ".GIT/config", "dir/.Git/file", "a//b", "./a"):
            with self.subTest(path=bad_path):
                result = deploy_target.handle(
                    make_request(self.target, base, {bad_path: new_file(b"x")})
                )
                self.assertIn("error", result)
        result = deploy_target.handle(
            make_request(self.target, base, {"a.txt": new_file(b"new")},
                         revision="")
        )
        self.assertIn("error", result)
        bad_b64 = make_request(self.target, base, {"a.txt": {
            "data": "!!!", "sha256": sha256(b"new"), "mode": 420
        }})
        self.assertIn("error", deploy_target.handle(bad_b64))
        bad_sha = make_request(self.target, base, {"a.txt": {
            "data": base64.b64encode(b"new").decode(),
            "sha256": "0" * 64,
            "mode": 420,
        }})
        self.assertIn("error", deploy_target.handle(bad_sha))
        bad_mode = make_request(self.target, base, {"a.txt": {
            "data": base64.b64encode(b"new").decode(),
            "sha256": sha256(b"new"),
            "mode": 400,
        }})
        self.assertIn("error", deploy_target.handle(bad_mode))
        with patch.object(deploy_target, "LIMIT", 4):
            too_large = make_request(self.target, base, {
                "a.txt": new_file(b"12345")
            })
            self.assertIn("error", deploy_target.handle(too_large))

    def test_manifest_normalization_conflicts_rejected(self):
        cases = [
            (
                {},
                {
                    "Files/a.txt": new_file(b"a"),
                    "files/b.txt": new_file(b"b"),
                },
            ),
            (
                {},
                {
                    "caf\u00e9": new_file(b"a"),
                    "cafe\u0301": new_file(b"b"),
                },
            ),
            (
                {"A": old_file(b"old")},
                {"a/b.txt": new_file(b"new")},
            ),
            (
                {"Docs/x.txt": old_file(b"old")},
                {"docs/y.txt": new_file(b"new")},
            ),
        ]
        for base, files in cases:
            with self.subTest(files=files):
                result = deploy_target.handle(
                    make_request(self.target, base, files)
                )
                self.assertIn("Conflicting paths", result["error"])
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), [])

    def test_verify_limits_match_caller(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        cases = [
            ([["true"]] * 17, "verify must be a list of at most 16 commands"),
            ([["x"] * 65], "verify must be a non-empty argv array"),
            ([["x" * 4097]], "verify argv must contain strings"),
            ([["   "]], "verify command requires an executable"),
            ([[1]], "verify argv must contain strings"),
        ]
        for verify, expected in cases:
            with self.subTest(expected=expected):
                result = deploy_target.handle(
                    make_request(self.target, base, files, verify=verify)
                )
                self.assertEqual(result["error"], expected)
        allowed = deploy_target.handle(
            make_request(
                self.target,
                base,
                files,
                verify=[["true"]] * 16,
            )
        )
        self.assertEqual(allowed["status"], "planned")

    def test_main_stdout_json_and_exit_status(self):
        self.write("a.txt", b"old")
        base = {"a.txt": old_file(b"old")}
        files = {"a.txt": new_file(b"new")}
        request = make_request(self.target, base, files)
        stdout = io.StringIO()
        with patch.object(deploy_target.sys, "stdin", io.StringIO(json.dumps(request))):
            with patch.object(deploy_target.sys, "stdout", stdout):
                code = deploy_target.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "planned")

        stdout = io.StringIO()
        with patch.object(deploy_target.sys, "stdin", io.StringIO("not-json")):
            with patch.object(deploy_target.sys, "stdout", stdout):
                code = deploy_target.main()
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(stdout.getvalue()))


if __name__ == "__main__":
    unittest.main()
