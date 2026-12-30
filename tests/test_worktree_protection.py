import errno
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from autosweep.cli import main
from autosweep.git import Repository
from autosweep.policy import auto, keep
from autosweep.preview import argument_paths, busy_paths, items
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox, run


class TestWorktreeProtection(Sandbox):
    def setUp(self):
        super().setUp()
        self.tree = self.home / "preview checkout"
        self.git("worktree", "add", "-qb", "feature", str(self.tree))
        self.admin = Path(run(self.tree, "rev-parse", "--absolute-git-dir"))
        self.touch(START)

    def touch(self, when):
        os.utime(self.tree, (when, when))

    def report(self, age=100, busy=frozenset(), cfg=None, repo=None, policy=None):
        rows = list(
            items(repo or Repository.open(self.repo), policy or self.policy(age, cfg), busy)
        )
        tree = next(row for row in rows if row.path == str(self.tree))
        return tree, {row.branch: row for row in rows if not row.path}

    def detach(self):
        run(self.tree, "switch", "-q", "--detach")
        self.touch(START)

    def unique(self):
        (self.tree / "tracked").write_text("committed")
        run(self.tree, "commit", "-qam", "change", when=START + DAY)
        self.touch(START)

    def test_combined_and_retained_branch(self):
        tree, branches = self.report(7)
        self.assertEqual((tree.action, branches["feature"].action), ("automatic", "automatic"))
        for kind, value in (("worktree", self.tree), ("directory", self.home), ("branch", "feat*")):
            with self.subTest(kind=kind):
                tree, branches = self.report(cfg=Settings(rules=[Rule(kind, str(value))]))
                self.assertEqual((tree.reason, branches["feature"].action), ("protected", "keep"))

    def test_tree_only_uses_latest_activity_and_keeps_branch(self):
        self.unique()
        self.assertEqual(self.report(90)[0].action, "keep")
        tree, branches = self.report(91)
        self.assertEqual((tree.reason, branches["feature"].action), ("tree_only", "keep"))
        self.touch(START + 2 * DAY)
        self.assertEqual(self.report(91)[0].action, "keep")
        self.assertEqual(self.report(92)[0].reason, "tree_only")
        cfg = Settings()
        cfg.days["inactive"] = 120
        self.assertEqual(self.report(92, cfg=cfg)[0].action, "keep")

    def test_open_or_uncertain_pr_blocks_tree_only(self):
        self.unique()
        for reason in ("open", "mismatch", "github_error", "incomplete"):
            policy = self.policy()
            with patch.object(policy, "classify", return_value=keep(reason)):
                tree, branches = self.report(policy=policy)
                self.assertEqual((tree.reason, branches["feature"].action), (reason, "keep"))

    def test_detached_age_and_tag_reachability(self):
        self.detach()
        run(self.tree, "commit", "--allow-empty", "-qm", "detached", when=START + DAY)
        self.touch(START)
        self.assertEqual(self.report()[0].action, "keep")
        run(self.tree, "tag", "-a", "anchor", "-m", "saved")
        self.assertEqual(self.report(7)[0].action, "keep")
        self.assertEqual(self.report(8)[0].reason, "detached")
        self.touch(START + 2 * DAY)
        self.assertEqual(self.report(8)[0].action, "keep")

    def test_detached_needs_a_surviving_ref(self):
        self.unique()
        self.detach()
        policy = self.policy(15)
        self.assertEqual(self.report(policy=policy)[0].reason, "detached")
        with patch.object(policy, "classify", return_value=auto("closed")):
            self.assertEqual(self.report(policy=policy)[0].action, "keep")

    def test_operation_markers_and_reservations(self):
        for marker in ("MERGE_HEAD", "REBASE_HEAD", "index.lock", "HEAD.lock", "sequencer"):
            with self.subTest(marker=marker):
                path = self.admin / marker
                path.touch()
                try:
                    tree, branches = self.report()
                    self.assertEqual(
                        (tree.reason, branches["feature"].action), ("operation", "keep")
                    )
                finally:
                    path.unlink()
        self.detach()
        self.git("branch", "stacked")
        rebase = self.admin / "rebase-merge"
        rebase.mkdir()
        (rebase / "head-name").write_text("refs/heads/feature\n")
        (rebase / "update-refs").write_text(f"refs/heads/stacked\n{self.tip}\n{'0' * 40}\n")
        tree, branches = self.report()
        self.assertEqual(tree.reason, "operation")
        for name in ("feature", "stacked"):
            self.assertEqual(branches[name].reason, "operation")
        (rebase / "update-refs").write_text("truncated")
        self.assertEqual(self.report()[1]["stacked"].action, "keep")

    def test_attached_operation_reserves_original_branch(self):
        self.git("branch", "original")
        state = self.admin / "rebase-merge"
        state.mkdir()
        head = state / "head-name"
        head.write_text("refs/heads/original\n")
        tree, branches = self.report()
        self.assertEqual((tree.reason, branches["original"].reason), ("operation", "operation"))
        head.write_text("refs/heads/original\n\n")
        self.assertEqual(self.report()[1]["original"].reason, "incomplete")

    def test_bisect_preserves_literal_ref_prefix(self):
        name = "refs/heads/other"
        run(self.tree, "switch", "-qc", name)
        for i in range(4):
            run(self.tree, "commit", "--allow-empty", "-qm", str(i))
        run(self.tree, "bisect", "start", "HEAD", "HEAD~4")
        tree, branches = self.report()
        self.assertEqual((tree.reason, branches[name].reason), ("operation", "operation"))

    def test_shared_branch_cannot_bypass_tree_only_grace(self):
        other = self.home / "second"
        self.git("worktree", "add", "--force", "-q", str(other), "feature")
        (other / "tracked").write_text("unsaved")
        tree, branches = self.report(7)
        self.assertEqual((tree.action, branches["feature"].action), ("keep", "keep"))

    def test_uninspectable_file_type_is_kept(self):
        os.mkfifo(self.tree / "pipe")
        tree, branches = self.report()
        self.assertEqual((tree.reason, branches["feature"].action), ("incomplete", "keep"))

    def test_untracked_symlink_is_not_followed(self):
        elsewhere = self.home / "separate"
        elsewhere.mkdir()
        (elsewhere / "private").write_text("private")
        (self.tree / "alias").symlink_to(elsewhere)
        tree, branches = self.report()
        self.assertEqual((tree.action, tree.files), ("review", ("alias",)))
        self.assertEqual(branches["feature"].action, "keep")

    def test_directory_replaced_with_symlink_during_scan_is_kept(self):
        directory = self.tree / "dir"
        directory.mkdir()
        (directory / "file").write_text("tracked")
        run(self.tree, "add", "dir")
        run(self.tree, "commit", "-qm", "tracked directory")
        self.git("merge", "--no-ff", "-qm", "merge", "feature")
        self.touch(START)
        self.assertEqual(self.report()[0].action, "automatic")
        elsewhere = self.home / "separate"
        elsewhere.mkdir()
        (elsewhere / "file").write_text("tracked")
        displaced = self.home / "original"
        scandir = os.scandir
        replaced = False

        def replace_directory(path):
            nonlocal replaced
            actual = (
                Path(os.readlink(f"/proc/self/fd/{path}")) if isinstance(path, int) else Path(path)
            )
            if actual == directory and not replaced:
                directory.rename(displaced)
                directory.symlink_to(elsewhere)
                replaced = True
            return scandir(path)

        with patch("os.scandir", side_effect=replace_directory):
            tree, branches = self.report()
        self.assertTrue(replaced)
        self.assertEqual((tree.action, branches["feature"].action), ("keep", "keep"))

    def test_directory_replaced_with_symlink_before_open_is_not_scanned(self):
        directory = self.tree / "dir"
        directory.mkdir()
        (directory / "file").write_text("tracked")
        run(self.tree, "add", "dir")
        run(self.tree, "commit", "-qm", "tracked directory")
        self.git("merge", "--no-ff", "-qm", "merge", "feature")
        self.touch(START)
        elsewhere = self.home / "separate"
        elsewhere.mkdir()
        (elsewhere / "file").write_text("tracked")
        displaced = self.home / "original"
        open_directory = os.open
        scandir = os.scandir
        replaced = False

        def replace_before_open(path, flags, *args, **kwargs):
            nonlocal replaced
            if path == "dir" and kwargs.get("dir_fd") is not None:
                directory.rename(displaced)
                directory.symlink_to(elsewhere)
                replaced = True
            return open_directory(path, flags, *args, **kwargs)

        def reject_external_scan(path):
            actual = (
                Path(os.readlink(f"/proc/self/fd/{path}")) if isinstance(path, int) else Path(path)
            )
            self.assertNotEqual(actual.resolve(), elsewhere)
            return scandir(path)

        with (
            patch("os.open", side_effect=replace_before_open),
            patch("os.scandir", side_effect=reject_external_scan),
        ):
            tree, branches = self.report()
        self.assertTrue(replaced)
        self.assertEqual((tree.action, branches["feature"].action), ("keep", "keep"))

    def test_same_tip_switch_cannot_release_current_branch(self):
        self.git("branch", "other")
        repo = Repository.open(self.repo)
        policy = self.policy()
        run(self.tree, "switch", "-q", "other")
        tree, branches = self.report(repo=repo, policy=policy)
        self.assertEqual(tree.reason, "incomplete")
        self.assertEqual(branches["other"].action, "keep")

    def test_unknown_files_report_names_only(self):
        files = [".env", "dist/cache.sqlite", "dist/out.js", "dist/sub/my notes", "personal.key"]
        secret = "synthetic-private-value"
        for name in files:
            path = self.tree / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(secret)
        main(["setup", "explicit", str(self.tree)])
        with patch("autosweep.cli.busy_paths", return_value=set()):
            for options in (["--json"], []):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(["preview", *options]), 0)
                self.assertNotIn(secret, out.getvalue() + err.getvalue())
                if options:
                    rows = json.loads(out.getvalue())["items"]
                    tree = next(row for row in rows if row["path"] == str(self.tree))
                    self.assertEqual(tree["action"], "review")
                    self.assertCountEqual(tree["files"], files)
                    self.assertTrue(all(row["action"] == "keep" for row in rows if not row["path"]))
                else:
                    for name in files:
                        self.assertIn(name, out.getvalue())
        self.assertEqual(self.report(busy=None)[0].reason, "usage_unknown")

    def test_unlisted_file_and_unreadable_directory(self):
        output = self.tree / "dist"
        output.mkdir()
        (output / ".git").write_text("private")
        tree, branches = self.report()
        self.assertEqual((tree.action, branches["feature"].action), ("review", "keep"))
        self.assertIn("dist/.git", tree.files)
        scandir = os.scandir

        def denied(path):
            actual = (
                Path(os.readlink(f"/proc/self/fd/{path}")) if isinstance(path, int) else Path(path)
            )
            if actual == output:
                raise PermissionError
            return scandir(path)

        with patch("os.scandir", side_effect=denied):
            tree, branches = self.report()
            self.assertEqual((tree.reason, branches["feature"].action), ("incomplete", "keep"))

    def test_preview_serving_checkout_from_elsewhere(self):
        # Only the server argument refers to the tree. No listener or real preview is needed.
        alias = self.home / "alias"
        alias.symlink_to(self.tree)
        command = [sys.executable, "-c", "import time; time.sleep(30)", f"--root={alias}"]
        with subprocess.Popen(command, cwd=self.home) as process:
            try:
                proc = Path("/proc") / str(process.pid)
                iterdir = Path.iterdir

                def isolated(path):
                    return iter([proc]) if path == Path("/proc") else iterdir(path)

                with patch.object(Path, "iterdir", isolated):
                    tree, branches = self.report(busy=busy_paths())
                self.assertEqual((tree.reason, branches["feature"].action), ("busy", "keep"))
            finally:
                process.terminate()

    def test_long_invalid_process_argument_does_not_hide_busy_checkout(self):
        command = [
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            "--data=/" + "x" * 256,
            f"--root={self.tree}",
        ]
        with subprocess.Popen(command, cwd=self.home) as process:
            try:
                proc = Path("/proc") / str(process.pid)
                iterdir = Path.iterdir

                def isolated(path):
                    return iter([proc]) if path == Path("/proc") else iterdir(path)

                with patch.object(Path, "iterdir", isolated):
                    tree, branches = self.report(busy=busy_paths())
                self.assertEqual((tree.reason, branches["feature"].action), ("busy", "keep"))
            finally:
                process.terminate()

    def test_process_argument_permission_failure_is_not_ignored(self):
        proc = self.home / "fake-proc"
        proc.mkdir()
        (proc / "cmdline").write_bytes(b"--root=/hidden\0")
        with (
            patch.object(Path, "resolve", side_effect=PermissionError(errno.EACCES, "denied")),
            self.assertRaises(PermissionError),
        ):
            list(argument_paths(proc, self.home))
