import base64
import copy
import hashlib
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import deploy

GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_TERMINAL_PROMPT="0",
)


def git(root, *args):
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=GIT_ENV,
        check=True,
    )
    return proc.stdout


def write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)


class RepoCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        self.target = self.base / "mock_target.py"
        self.target.write_text("# mock deploy_target\n", encoding="utf-8")

    def seed(self):
        write(
            self.repo / ".gitignore",
            ".env\n.env.*\n*.log\nnode_modules/\n",
        )
        write(self.repo / ".hidden", "hidden\n")
        write(self.repo / "docs/readme.txt", "v1\n")
        write(self.repo / "scripts/tool.py", "tool v1\n", 0o755)
        return self.commit("v1")

    def commit(self, message):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def run_main(self, argv, replies, hosts):
        calls = []

        def fake_invoke(host, request, code, action):
            calls.append((host, copy.deepcopy(request), code, action))
            reply = replies(host, request, action) if callable(replies) else replies
            if isinstance(reply, Exception):
                raise reply
            return deploy.validate_reply(reply, action)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(deploy.control, "configure") as configured, \
                patch.object(deploy.remote, "hosts", return_value=list(hosts)) as allowed, \
                patch.object(deploy, "TARGET", self.target), \
                patch.object(deploy, "invoke", side_effect=fake_invoke), \
                redirect_stdout(out), redirect_stderr(err):
            rc = deploy.main(argv)
        return rc, out.getvalue(), err.getvalue(), calls, configured, allowed


class ManifestTest(RepoCase):
    def test_clean_head_manifest_and_request(self):
        revision = self.seed()
        request = deploy.build_request(self.repo, "~/Projects/worker")
        self.assertEqual(request["action"], "plan")
        self.assertEqual(request["target"], "~/Projects/worker")
        self.assertEqual(request["revision"], revision)
        self.assertEqual(request["verify"], [["python3", "-B", "scripts/smoke.py"]])
        expected = {
            ".gitignore",
            ".hidden",
            "docs/readme.txt",
            "scripts/tool.py",
        }
        self.assertEqual(set(request["base"]), expected)
        self.assertEqual(set(request["files"]), expected)
        for path, item in request["base"].items():
            self.assertEqual(set(item), {"sha256", "mode"})
            self.assertEqual(len(item["sha256"]), 64)
            self.assertNotIn("data", item)
        self.assertEqual(request["base"]["docs/readme.txt"]["mode"], 420)
        self.assertEqual(request["base"]["scripts/tool.py"]["mode"], 493)
        self.assertEqual(request["files"]["docs/readme.txt"]["mode"], 420)
        self.assertEqual(request["files"]["scripts/tool.py"]["mode"], 493)
        data = base64.b64decode(request["files"]["docs/readme.txt"]["data"])
        self.assertEqual(data, b"v1\n")
        self.assertEqual(
            request["files"]["docs/readme.txt"]["sha256"],
            hashlib.sha256(b"v1\n").hexdigest(),
        )
        self.assertEqual(
            request["files"][".hidden"]["sha256"],
            hashlib.sha256(b"hidden\n").hexdigest(),
        )
        same = deploy.build_request(self.repo, str(self.repo))
        self.assertEqual(same["target"], str(self.repo))
        self.assertEqual(same["files"], request["files"])

    def test_git_environment_cannot_redirect_repository(self):
        revision = self.seed()
        polluted = {
            name: str(self.base / ("missing-" + name))
            for name in (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_COMMON_DIR",
            )
        }
        with patch.dict(os.environ, polluted):
            request = deploy.build_request(self.repo, "~/x")
        self.assertEqual(request["revision"], revision)
        self.assertIn("docs/readme.txt", request["files"])

    def test_manifest_conflicts_rejected(self):
        cases = [
            ["Files/a.txt", "files/b.txt"],
            ["caf\u00e9", "cafe\u0301"],
            ["A", "a/b.txt"],
            ["Docs/x.txt", "docs/y.txt"],
        ]
        for paths in cases:
            with self.subTest(paths=paths), self.assertRaisesRegex(
                ValueError, "Conflicting paths"
            ):
                deploy._check_manifest_paths(paths)
        deploy._check_manifest_paths(["A/x.txt", "A/y.txt", "b/z.txt"])

    def test_git_blob_size_checked_before_read(self):
        self.seed()
        original = deploy._git

        def fake(source, *args):
            if args[:2] == ("cat-file", "-s"):
                return b"999999999\n"
            if args[:2] == ("cat-file", "blob"):
                raise AssertionError("blob read after oversized size")
            return original(source, *args)

        with patch.object(deploy, "_git", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                deploy.build_request(self.repo, "~/x")

    def test_base_manifest_cumulative_limit(self):
        small = self.base / "small"
        small.mkdir()
        git(small, "init", "-q")
        git(small, "config", "user.name", "Test")
        git(small, "config", "user.email", "test@example.com")
        write(small / "a", "a")
        write(small / "b", "b")
        git(small, "add", "-A")
        git(small, "commit", "-q", "-m", "small")
        with patch.object(deploy, "LIMIT", 1):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                deploy.build_request(small, "~/x", working_tree=True)

    def test_working_tree_rejects_gitlink_and_directory(self):
        self.seed()
        head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            head,
            "vendored",
        )
        with self.assertRaisesRegex(ValueError, "submodule"):
            deploy.build_request(self.repo, "~/x", working_tree=True)
        git(self.repo, "update-index", "--force-remove", "vendored")
        (self.repo / "docs/readme.txt").unlink()
        (self.repo / "docs/readme.txt").mkdir()
        with self.assertRaisesRegex(ValueError, "directory"):
            deploy.build_request(self.repo, "~/x", working_tree=True)

    def test_source_must_be_git_root(self):
        self.seed()
        subdir = self.repo / "docs"
        for kwargs in ({}, {"working_tree": True}):
            with self.subTest(**kwargs), self.assertRaisesRegex(ValueError, "root"):
                deploy.build_request(subdir, "~/x", **kwargs)

    def test_clean_check_and_ignored_files(self):
        self.seed()
        write(self.repo / "notes.txt", "untracked\n")
        with self.assertRaisesRegex(ValueError, "not clean"):
            deploy.build_request(self.repo, "~/x")
        (self.repo / "notes.txt").unlink()
        write(self.repo / ".env", "SECRET_TOKEN=do-not-send\n")
        write(self.repo / "debug.log", "secret log line\n")
        write(self.repo / "node_modules/pkg/index.js", "dependency\n")
        write(self.repo / ".hidden-note", "visible hidden\n")
        write(self.repo / "credentials.json", '{"token":"exclude"}\n')
        write(self.repo / "private.key", "exclude\n")
        request = deploy.build_request(self.repo, "~/x", working_tree=True)
        files = set(request["files"])
        self.assertIn(".hidden-note", files)
        self.assertNotIn(".env", files)
        self.assertNotIn("debug.log", files)
        self.assertNotIn("credentials.json", files)
        self.assertNotIn("private.key", files)
        self.assertNotIn("node_modules/pkg/index.js", files)
        self.assertNotIn(".git", files)
        self.assertNotIn("SECRET_TOKEN", json.dumps(request))

    def test_working_tree_uses_git_base_and_live_files(self):
        revision = self.seed()
        write(self.repo / "docs/readme.txt", "v2 working\n", 0o755)
        (self.repo / "scripts/tool.py").unlink()
        write(self.repo / "new/extra.py", "extra\n")
        request = deploy.build_request(self.repo, "~/x", working_tree=True)
        self.assertEqual(request["revision"], revision)
        old = hashlib.sha256(b"v1\n").hexdigest()
        new = hashlib.sha256(b"v2 working\n").hexdigest()
        self.assertEqual(request["base"]["docs/readme.txt"]["sha256"], old)
        self.assertEqual(request["base"]["docs/readme.txt"]["mode"], 420)
        self.assertIn("scripts/tool.py", request["base"])
        self.assertEqual(request["files"]["docs/readme.txt"]["sha256"], new)
        self.assertEqual(request["files"]["docs/readme.txt"]["mode"], 493)
        self.assertEqual(
            base64.b64decode(request["files"]["docs/readme.txt"]["data"]),
            b"v2 working\n",
        )
        self.assertNotIn("scripts/tool.py", request["files"])
        self.assertEqual(request["files"]["new/extra.py"]["mode"], 420)
        self.assertEqual(
            base64.b64decode(request["files"]["new/extra.py"]["data"]),
            b"extra\n",
        )

    def test_explicit_older_base_reads_git_objects(self):
        first = self.seed()
        write(self.repo / "docs/readme.txt", "v2\n")
        write(self.repo / "added.txt", "added\n")
        second = self.commit("v2")
        request = deploy.build_request(self.repo, "~/x", base=first)
        self.assertEqual(request["revision"], second)
        self.assertIn("docs/readme.txt", request["base"])
        self.assertNotIn("added.txt", request["base"])
        self.assertEqual(
            request["base"]["docs/readme.txt"]["sha256"],
            hashlib.sha256(b"v1\n").hexdigest(),
        )
        self.assertIn("added.txt", request["files"])
        self.assertEqual(
            request["files"]["docs/readme.txt"]["sha256"],
            hashlib.sha256(b"v2\n").hexdigest(),
        )
        short = first[:12]
        short_request = deploy.build_request(self.repo, "~/x", base=short)
        self.assertEqual(short_request["base"], request["base"])

    def test_invalid_commit_and_dirty_rejected(self):
        self.seed()
        for bad in ("", "-x", "missing-ref", "HEAD bad", "HEAD\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                deploy.build_request(self.repo, "~/x", base=bad)
        write(self.repo / "docs/readme.txt", "dirty\n")
        with self.assertRaisesRegex(ValueError, "not clean"):
            deploy.build_request(self.repo, "~/x")

    def test_symlink_and_submodule_rejected(self):
        self.seed()
        os.symlink("docs/readme.txt", self.repo / "link")
        with self.assertRaisesRegex(ValueError, "symlink"):
            deploy.build_request(self.repo, "~/x", working_tree=True)
        os.unlink(self.repo / "link")
        head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            head,
            "vendored",
        )
        git(self.repo, "commit", "-q", "-m", "submodule")
        with self.assertRaisesRegex(ValueError, "symlink or submodule"):
            deploy.build_request(self.repo, "~/x")

    def test_size_limit_and_verify_validation(self):
        self.seed()
        with patch.object(deploy, "LIMIT", 4):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                deploy.build_request(self.repo, "~/x")
        self.assertEqual(
            deploy.parse_verify([]), [["python3", "-B", "scripts/smoke.py"]]
        )
        self.assertEqual(
            deploy.parse_verify(['["python3", "-c", "pass"]', '["true"]']),
            [["python3", "-c", "pass"], ["true"]],
        )
        bad_values = [
            "not json",
            "{}",
            '"python3"',
            "[]",
            "[1]",
            '[""]',
            '["   "]',
            '["python3", "a\\u0000b"]',
            json.dumps(["python3"] * 65),
            json.dumps(["x" * 4097]),
        ]
        for value in bad_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                deploy.parse_verify([value])
        with self.assertRaisesRegex(ValueError, "at most 16 commands"):
            deploy.parse_verify(['["true"]'] * 17)
        self.assertEqual(len(deploy.parse_verify(['["true"]'] * 16)), 16)
        with self.assertRaisesRegex(ValueError, "at most 16 commands"):
            deploy.build_request(
                self.repo, "~/x", verify=[["true"]] * 17
            )
        self.assertEqual(
            len(deploy.build_request(self.repo, "~/x", verify=[["true"]] * 16)[
                "verify"
            ]),
            16,
        )

    def test_check_path(self):
        for good in (".gitignore", "a/b.txt", ".hidden/dir/.file"):
            self.assertEqual(deploy.check_path(good), good)
        for bad in (
            "",
            "/abs",
            "../x",
            "a/../b",
            "./a",
            "a/.",
            "a//b",
            "a/.git/b",
            ".git/config",
            ".GIT/config",
            "x/.Git/y",
            "a/",
            "a\0b",
            "x" * 4097,
            None,
            3,
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                deploy.check_path(bad)


class InvokeTest(unittest.TestCase):
    request = {
        "action": "plan",
        "target": "~/Projects/worker",
        "base": {},
        "files": {},
        "revision": "a" * 40,
        "verify": [["python3", "-c", "pass"]],
    }
    reply = {
        "status": "planned",
        "changed": ["docs/readme.txt"],
        "removed": [],
        "revision": "a" * 40,
        "backup": None,
        "verification": [{"argv": ["python3", "-c", "pass"], "returncode": 0}],
    }

    def proc(self, stdout, returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout, "SECRET-STDERR")

    def test_ssh_command_arguments_and_quoting(self):
        code = "def handle(x):\n    return {'x': \"it's\"}\n"
        proc = self.proc(json.dumps(dict(self.reply, extra="LEAK")))
        with patch.object(deploy.subprocess, "run", return_value=proc) as run:
            result = deploy.invoke("box", self.request, code, "plan")
        self.assertEqual(result, self.reply)
        self.assertNotIn("extra", result)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[1:5], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
        self.assertEqual(argv[5], "box")
        self.assertEqual(argv[6], "python3 -B -c " + shlex.quote(code))
        kwargs = run.call_args.kwargs
        self.assertNotIn("shell", kwargs)
        self.assertEqual(json.loads(kwargs["input"]), self.request)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], deploy.PLAN_TIMEOUT)
        self.assertFalse(kwargs["check"])

    def test_timeout_covers_verify_count_and_plan_is_short(self):
        request = copy.deepcopy(self.request)
        request["verify"] = [["true"], ["false"], ["true"]]
        plan_reply = self.proc(json.dumps(self.reply))
        apply_reply = self.proc(
            json.dumps(dict(copy.deepcopy(self.reply), status="applied"))
        )
        cases = [
            ("plan", plan_reply, deploy.PLAN_TIMEOUT),
            (
                "apply",
                apply_reply,
                deploy.TRANSFER_TIMEOUT + 3 * deploy.VERIFY_TIMEOUT,
            ),
        ]
        for action, proc, expected in cases:
            with self.subTest(action=action):
                with patch.object(
                    deploy.subprocess, "run", return_value=proc
                ) as run:
                    deploy.invoke("box", request, "code", action)
                self.assertEqual(run.call_args.kwargs["timeout"], expected)
        self.assertLess(
            deploy.PLAN_TIMEOUT,
            deploy.TRANSFER_TIMEOUT + deploy.VERIFY_TIMEOUT,
        )
        one = copy.deepcopy(request)
        one["verify"] = [["true"]]
        with patch.object(
            deploy.subprocess, "run", return_value=apply_reply
        ) as run:
            deploy.invoke("box", one, "code", "apply")
        self.assertGreaterEqual(
            run.call_args.kwargs["timeout"],
            deploy.VERIFY_TIMEOUT + deploy.TRANSFER_TIMEOUT,
        )

    def test_local_command(self):
        code = "print('local')\n"
        proc = self.proc(json.dumps(self.reply))
        with patch.object(deploy.subprocess, "run", return_value=proc) as run:
            result = deploy.invoke("local", self.request, code, "plan")
        self.assertEqual(result, self.reply)
        self.assertEqual(
            run.call_args.args[0], [sys.executable, "-B", "-c", code]
        )

    def test_error_reply_and_secret_stderr_hidden(self):
        reply = {
            "error": "short failure",
            "backup": "/tmp/backup",
            "rolled_back": True,
        }
        proc = self.proc(json.dumps(reply), 1)
        with patch.object(deploy.subprocess, "run", return_value=proc):
            with self.assertRaises(deploy.DeployError) as caught:
                deploy.invoke("box", self.request, "code", "plan")
        exc = caught.exception
        self.assertEqual(str(exc), "short failure")
        self.assertEqual(exc.backup, "/tmp/backup")
        self.assertIs(exc.rolled_back, True)
        self.assertNotIn("SECRET", str(exc))
        self.assertNotIn("SECRET", json.dumps(exc.payload()))

    def test_failures_are_concise(self):
        cases = [
            (self.proc("not json", 2), "Target command failed"),
            (self.proc("[]", 0), "Invalid target response"),
            (self.proc("", 1), "Target command failed"),
            (self.proc(json.dumps({"error": "x" * 500}), 1), "x" * 240),
        ]
        for proc, expected in cases:
            with self.subTest(expected=expected[:20]):
                with patch.object(deploy.subprocess, "run", return_value=proc):
                    with self.assertRaises(deploy.DeployError) as caught:
                        deploy.invoke("box", self.request, "code", "plan")
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("SECRET", str(caught.exception))

        with patch.object(
            deploy.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("ssh", 120),
        ) as run:
            with self.assertRaises(deploy.DeployError) as caught:
                deploy.invoke("box", self.request, "code", "plan")
        message = str(caught.exception)
        self.assertIn("timed out", message)
        self.assertIn("uncertain", message)
        self.assertIn("check", message)
        self.assertIn("retry", message)
        run.assert_called_once()
        with patch.object(
            deploy.subprocess, "run", side_effect=FileNotFoundError("ssh")
        ):
            with self.assertRaisesRegex(deploy.DeployError, "Cannot start"):
                deploy.invoke("box", self.request, "code", "plan")

    def test_invalid_responses_rejected(self):
        mutations = [
            lambda item: item.update(status="applied"),
            lambda item: item.update(changed="a"),
            lambda item: item.update(changed=["/abs"]),
            lambda item: item.update(changed=["../x"]),
            lambda item: item.update(changed=["a/.git/b"]),
            lambda item: item.update(removed=[1]),
            lambda item: item.update(revision=""),
            lambda item: item.update(revision=3),
            lambda item: item.update(backup=3),
            lambda item: item.update(verification=None),
            lambda item: item.update(verification=[{"argv": [], "returncode": 0}]),
            lambda item: item.update(
                verification=[{"argv": ["python3"], "returncode": True}]
            ),
            lambda item: item.update(
                verification=[{"argv": ["python3"], "returncode": "0"}]
            ),
            lambda item: item.update(verification=[{"argv": ["python3"]}]),
            lambda item: item.update(
                verification=[
                    {"argv": ["true"], "returncode": 0}
                ] * 17
            ),
        ]
        for mutate in mutations:
            reply = copy.deepcopy(self.reply)
            mutate(reply)
            with self.subTest(reply=reply):
                with patch.object(
                    deploy.subprocess, "run", return_value=self.proc(json.dumps(reply))
                ):
                    with self.assertRaises(deploy.DeployError):
                        deploy.invoke("box", self.request, "code", "plan")
        unchanged = copy.deepcopy(self.reply)
        unchanged["status"] = "unchanged"
        with patch.object(
            deploy.subprocess, "run", return_value=self.proc(json.dumps(unchanged))
        ):
            self.assertEqual(
                deploy.invoke("box", self.request, "code", "plan")["status"],
                "unchanged",
            )
        applied = dict(copy.deepcopy(self.reply), status="applied")
        with patch.object(
            deploy.subprocess, "run", return_value=self.proc(json.dumps(applied))
        ):
            self.assertEqual(
                deploy.invoke("box", self.request, "code", "apply")["status"],
                "applied",
            )
            with self.assertRaises(deploy.DeployError):
                deploy.invoke("box", self.request, "code", "plan")


class CliTest(RepoCase):
    def planned(self, request, action="plan", status=None):
        base = request["base"]
        files = request["files"]
        changed = sorted(
            path
            for path, item in files.items()
            if path not in base
            or base[path]["sha256"] != item["sha256"]
            or base[path]["mode"] != item["mode"]
        )
        removed = sorted(set(base) - set(files))
        return {
            "status": status or ("planned" if action == "plan" else "applied"),
            "changed": changed,
            "removed": removed,
            "revision": request["revision"],
            "backup": None,
            "verification": [
                {"argv": item, "returncode": 0} for item in request["verify"]
            ],
        }

    def test_default_plan_local_and_configure(self):
        self.seed()
        replies = lambda host, req, action: self.planned(req, action)
        rc, out, err, calls, configured, allowed = self.run_main(
            ["--source", str(self.repo)], replies, ["box"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        configured.assert_called_once_with()
        allowed.assert_called_once_with()
        self.assertEqual(len(calls), 1)
        host, request, code, action = calls[0]
        self.assertEqual((host, action), ("local", "plan"))
        self.assertEqual(code, "# mock deploy_target\n")
        self.assertEqual(request["target"], "~/Projects/codex-opencode-worker")
        self.assertEqual(request["verify"], [["python3", "-B", "scripts/smoke.py"]])
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["host"], "local")
        self.assertEqual(lines[0]["action"], "plan")
        self.assertEqual(lines[0]["status"], "planned")
        self.assertEqual(lines[0]["revision"], request["revision"])
        self.assertIsNone(lines[0]["backup"])
        self.assertEqual(lines[0]["verification"][0]["returncode"], 0)

    def test_host_order_apply_and_custom_verify(self):
        self.seed()
        calls = []

        def replies(host, req, action):
            calls.append((host, action))
            return self.planned(req, action)

        def fake_invoke(host, request, code, action):
            return deploy.validate_reply(replies(host, request, action), action)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(deploy.control, "configure"), \
                patch.object(deploy.remote, "hosts", return_value=["box", "two"]), \
                patch.object(deploy, "TARGET", self.target), \
                patch.object(deploy, "invoke", side_effect=fake_invoke) as invoked, \
                redirect_stdout(out), redirect_stderr(err):
            rc = deploy.main(
                [
                    "--host",
                    "box",
                    "--host",
                    "local",
                    "--host",
                    "box",
                    "--source",
                    str(self.repo),
                    "--target",
                    "~/custom",
                    "--verify",
                    '["python3", "-c", "pass"]',
                    "--verify",
                    '["true"]',
                    "--apply",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(
            calls,
            [
                ("box", "plan"),
                ("local", "plan"),
                ("box", "apply"),
                ("local", "apply"),
            ],
        )
        self.assertEqual(invoked.call_count, 4)
        requests = [call.args[1] for call in invoked.call_args_list]
        self.assertTrue(all(item["target"] == "~/custom" for item in requests))
        self.assertTrue(
            all(
                item["verify"] == [["python3", "-c", "pass"], ["true"]]
                for item in requests
            )
        )
        self.assertEqual([item["action"] for item in requests], [
            "plan",
            "plan",
            "apply",
            "apply",
        ])
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(
            [(line["host"], line["action"], line["status"]) for line in lines],
            [
                ("box", "plan", "planned"),
                ("local", "plan", "planned"),
                ("box", "apply", "applied"),
                ("local", "apply", "applied"),
            ],
        )

    def test_apply_unchanged_runs_health_check(self):
        self.seed()

        def replies(host, req, action):
            reply = self.planned(req, action, "unchanged")
            reply["verification"] = [
                {"argv": ["python3", "-B", "scripts/smoke.py"], "returncode": 0}
            ]
            return reply

        rc, out, err, calls, _, _ = self.run_main(
            ["--host", "local", "--source", str(self.repo), "--apply"],
            replies,
            ["box"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual([call[3] for call in calls], ["plan", "apply"])
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([line["status"] for line in lines], ["unchanged", "unchanged"])

    def test_whitelist_and_configure_errors(self):
        self.seed()
        rc, out, err, calls, configured, _ = self.run_main(
            ["--host", "other", "--source", str(self.repo)],
            lambda host, req, action: self.planned(req, action),
            ["box"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        configured.assert_called_once_with()
        self.assertEqual(err, "")
        self.assertIn("Host not allowed", json.loads(out)["error"])

        rc, out, err, calls, _, _ = self.run_main(
            ["--host=-oProxyCommand=x", "--source", str(self.repo)],
            lambda host, req, action: self.planned(req, action),
            ["box"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertNotIn("ProxyCommand", out)

        with patch.object(deploy.control, "configure", side_effect=ValueError("bad config")), \
                patch.object(deploy.remote, "hosts", return_value=[]), \
                patch.object(deploy, "invoke") as invoked, \
                redirect_stdout(io.StringIO()) as output:
            rc = deploy.main(["--source", str(self.repo)])
        self.assertEqual(rc, 1)
        invoked.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["error"], "bad config")

    def test_dirty_rejected_and_working_tree_allowed(self):
        self.seed()
        write(self.repo / "docs/readme.txt", "dirty change\n")
        rc, out, err, calls, _, _ = self.run_main(
            ["--host", "local", "--source", str(self.repo)],
            lambda host, req, action: self.planned(req, action),
            ["box"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertIn("not clean", json.loads(out)["error"])
        rc, out, err, calls, _, _ = self.run_main(
            [
                "--host",
                "local",
                "--source",
                str(self.repo),
                "--working-tree",
            ],
            lambda host, req, action: self.planned(req, action),
            ["box"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        request = calls[0][1]
        self.assertEqual(
            base64.b64decode(request["files"]["docs/readme.txt"]["data"]),
            b"dirty change\n",
        )
        line = json.loads(out)
        self.assertEqual(line["changed"], ["docs/readme.txt"])

    def test_invalid_verify_and_missing_target(self):
        self.seed()
        rc, out, err, calls, _, _ = self.run_main(
            ["--host", "local", "--source", str(self.repo), "--verify", "bad"],
            lambda host, req, action: self.planned(req, action),
            ["box"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertIn("Invalid verify JSON", json.loads(out)["error"])
        with patch.object(deploy, "TARGET", self.base / "missing.py"):
            out = io.StringIO()
            with patch.object(deploy.control, "configure"), \
                    patch.object(deploy.remote, "hosts", return_value=[]), \
                    patch.object(deploy, "invoke") as invoked, redirect_stdout(out):
                rc = deploy.main(["--host", "local", "--source", str(self.repo)])
        self.assertEqual(rc, 1)
        invoked.assert_not_called()
        self.assertIn("Target script unavailable", json.loads(out.getvalue())["error"])

    def test_plan_failure_stops_before_apply(self):
        self.seed()
        calls = []

        def replies(host, req, action):
            calls.append((host, action))
            if host == "two":
                return deploy.DeployError("bad state", "/tmp/backup", False)
            return self.planned(req, action)

        rc, out, err, _, _, _ = self.run_main(
            [
                "--host",
                "box",
                "--host",
                "two",
                "--host",
                "three",
                "--source",
                str(self.repo),
                "--apply",
            ],
            replies,
            ["box", "two", "three"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [("box", "plan"), ("two", "plan")])
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["status"], "planned")
        self.assertEqual(lines[1]["host"], "two")
        self.assertEqual(lines[1]["action"], "plan")
        self.assertEqual(lines[1]["error"], "bad state")
        self.assertEqual(lines[1]["backup"], "/tmp/backup")
        self.assertIs(lines[1]["rolled_back"], False)
        self.assertEqual(err, "")

    def test_apply_failure_stops_remaining_targets(self):
        self.seed()
        calls = []

        def replies(host, req, action):
            calls.append((host, action))
            if host == "two" and action == "apply":
                return deploy.DeployError("verify failed", "/tmp/b", True)
            return self.planned(req, action)

        rc, out, err, _, _, _ = self.run_main(
            [
                "--host",
                "box",
                "--host",
                "two",
                "--host",
                "three",
                "--source",
                str(self.repo),
                "--apply",
            ],
            replies,
            ["box", "two", "three"],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(
            calls,
            [
                ("box", "plan"),
                ("two", "plan"),
                ("three", "plan"),
                ("box", "apply"),
                ("two", "apply"),
            ],
        )
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-1]["host"], "two")
        self.assertEqual(lines[-1]["action"], "apply")
        self.assertEqual(lines[-1]["error"], "verify failed")
        self.assertIs(lines[-1]["rolled_back"], True)
        self.assertEqual(
            [line["action"] for line in lines[:-1]],
            ["plan", "plan", "plan", "apply"],
        )
        self.assertEqual(err, "")


class EndToEndTest(RepoCase):
    def test_cli_and_real_target_plan_apply_rollback_and_drift(self):
        root = self.base / "e2e"
        source = root / "source"
        target = root / "target"
        home = root / "home"
        for path in (source, target, home):
            path.mkdir(parents=True)
        git(source, "init", "-q")
        for directory in (source, target):
            write(directory / "keep", "old", 0o644)
            write(directory / "remove", "old", 0o644)
        git(source, "add", ".")
        git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "base")
        write(source / "keep", "new", 0o755)
        (source / "remove").unlink()
        write(source / "added", "added", 0o644)
        write(target / "unrelated", "preserve", 0o644)
        env = dict(
            os.environ,
            HOME=str(home),
            OPENCODE_WORKER_HOSTS="",
        )
        command = [
            sys.executable,
            "-B",
            str(Path(deploy.__file__).resolve()),
            "--source",
            str(source),
            "--target",
            str(target),
            "--working-tree",
        ]

        def run(extra, ok):
            proc = subprocess.run(
                command + extra,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode == 0,
                ok,
                (proc.returncode, proc.stdout, proc.stderr),
            )
            self.assertEqual(proc.stderr, "")
            return [json.loads(line) for line in proc.stdout.splitlines()]

        good = json.dumps([
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "assert Path('keep').read_text() == 'new'; "
            "assert Path('keep').stat().st_mode & 0o777 == 0o755; "
            "assert Path('added').read_text() == 'added'; "
            "assert not Path('remove').exists()",
        ])
        planned = run(["--verify", good], True)
        self.assertEqual(len(planned), 1)
        self.assertEqual(
            (planned[0]["host"], planned[0]["action"], planned[0]["status"]),
            ("local", "plan", "planned"),
        )
        self.assertEqual(planned[0]["verification"], [])
        self.assertEqual((target / "keep").read_text(), "old")
        self.assertFalse((target / "added").exists())
        self.assertTrue((target / "remove").exists())

        bad = json.dumps([sys.executable, "-c", "raise SystemExit(9)"])
        failed_lines = run(["--apply", "--verify", bad], False)
        failed = failed_lines[-1]
        self.assertEqual(failed["action"], "apply")
        self.assertIn("Verification failed", failed["error"])
        self.assertIs(failed["rolled_back"], True)
        self.assertTrue(Path(failed["backup"]).is_dir())
        self.assertEqual((target / "keep").read_text(), "old")
        self.assertEqual(
            stat.S_IMODE((target / "keep").stat().st_mode), 420
        )
        self.assertTrue((target / "remove").exists())
        self.assertFalse((target / "added").exists())

        applied_lines = run(["--apply", "--verify", good], True)
        self.assertEqual(len(applied_lines), 2)
        self.assertEqual(applied_lines[0]["status"], "planned")
        applied = applied_lines[-1]
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["verification"]), 1)
        self.assertEqual(applied["verification"][0]["returncode"], 0)
        self.assertEqual((target / "keep").read_text(), "new")
        self.assertEqual(
            stat.S_IMODE((target / "keep").stat().st_mode), 493
        )
        self.assertEqual((target / "added").read_text(), "added")
        self.assertFalse((target / "remove").exists())
        self.assertEqual((target / "unrelated").read_text(), "preserve")

        again_lines = run(["--apply", "--verify", good], True)
        self.assertEqual(len(again_lines), 2)
        self.assertEqual(
            [line["status"] for line in again_lines],
            ["unchanged", "unchanged"],
        )
        self.assertEqual(len(again_lines[-1]["verification"]), 1)
        self.assertEqual((target / "unrelated").read_text(), "preserve")

        write(target / "keep", "user edit", 0o644)
        drift_lines = run(["--apply", "--verify", good], False)
        self.assertIn("drift", drift_lines[-1]["error"].lower())
        self.assertEqual((target / "keep").read_text(), "user edit")


if __name__ == "__main__":
    unittest.main()
