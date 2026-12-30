import io
import json
import os
import shutil
import subprocess
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from autosweep.cli import main
from autosweep.git import Repository
from autosweep.policy import Policy
from autosweep.preview import busy_paths, items
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox, create, run


class TestPreview(Sandbox):
    def setUp(self):
        super().setUp()
        self.tree = self.home / "out of tree"
        self.git("worktree", "add", "-qb", "test", str(self.tree))

    def report(self, busy=frozenset(), cfg=None):
        repo = Repository.open(self.repo)
        policy = Policy(repo, cfg or Settings(), int(time.time()))
        entries = list(items(repo, policy, busy))
        tree = next(i for i in entries if i.path == str(self.tree))
        branch = next(i for i in entries if i.branch == "test" and not i.path)
        return tree, branch

    def test_configured_filters_protect_only_affected_checkouts(self):
        # Test both an unused filter and a matching file without executing it.
        self.git("config", "filter.lfs.process", "touch filter-was-started")
        self.assertEqual(self.report()[0].action, "automatic")
        (self.tree / ".gitattributes").write_text("tracked filter=lfs\n")
        self.assertEqual(self.report()[0].reason, "filter")
        self.assertFalse((self.tree / "filter-was-started").exists())

    def test_clean_and_in_use(self):
        tree, branch = self.report()
        self.assertEqual((tree.action, branch.action), ("automatic", "automatic"))
        self.assertEqual(self.report({self.tree / "subdir"})[0].reason, "busy")
        self.assertEqual(self.report(None)[0].action, "keep")
        self.git("worktree", "lock", str(self.tree))
        self.assertEqual(self.report()[0].reason, "locked")
        self.assertEqual(self.report()[1].reason, "linked")

    def test_unknown_file_and_ignored_credentials(self):
        (self.tree / "dist").mkdir()
        (self.tree / "dist" / "note.txt").write_text("private note")
        (self.tree / ".env").write_text("private key")
        tree, branch = self.report()
        self.assertEqual(tree.action, "review")
        self.assertEqual(branch.action, "keep")
        self.assertCountEqual(tree.files, [".env", "dist/note.txt"])
        self.assertNotIn("private", str(tree))

    def test_dirty_and_protected(self):
        (self.tree / "tracked").write_text("editing")
        self.assertEqual(self.report()[0].reason, "dirty")
        run(self.tree, "add", "tracked")
        self.assertEqual(self.report()[0].reason, "dirty")
        cfg = Settings(rules=[Rule("worktree", str(self.tree))])
        self.assertEqual(self.report(cfg=cfg)[0].reason, "protected")

    def test_unavailable(self):
        self.tree.rename(self.home / "unmounted")
        tree, branch = self.report()
        self.assertEqual((tree.reason, branch.reason), ("unavailable", "linked"))

    def test_separate_checkout_retains_branch(self):
        (self.tree / "tracked").write_text("new work")
        run(self.tree, "commit", "-qam", "work", when=START + DAY)
        os.utime(self.tree, (START, START))
        tree, branch = self.report()
        self.assertEqual(tree.reason, "tree_only")
        self.assertEqual(branch.action, "keep")

    def test_detached_checkout(self):
        run(self.tree, "switch", "--detach", "-q", "HEAD")
        os.utime(self.tree, (START, START))
        self.assertEqual(self.report()[0].reason, "detached")
        run(self.tree, "commit", "--allow-empty", "-qm", "unique")
        os.utime(self.tree, (START, START))
        self.assertEqual(self.report()[0].action, "keep")

    def test_cli_does_not_modify_checkout(self):
        main(["setup", "explicit", str(self.tree)])
        refs = self.git("show-ref")
        before = self.git("worktree", "list", "--porcelain")
        index = Path(run(self.tree, "rev-parse", "--absolute-git-dir")) / "index"
        snapshot = index.read_bytes()
        with patch("autosweep.cli.busy_paths", return_value=set()):
            for args, expected in [
                (["--lang", "ja", "preview"], "自動削除候補"),
                (["--lang", "en", "preview"], "Automatic candidate"),
                (["preview", "--json"], '"automatic"'),
            ]:
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(args), 0)
                self.assertIn(expected, out.getvalue())
            self.assertEqual(json.loads(out.getvalue())["status"], "managed")
        self.assertEqual(refs, self.git("show-ref"))
        self.assertEqual(before, self.git("worktree", "list", "--porcelain"))
        self.assertEqual(index.read_bytes(), snapshot)

    def test_incomplete_item_returns_failure_and_continues(self):
        second = create(self.home / "second")
        main(["setup", "explicit", str(self.repo), str(second)])
        for reason in ("incomplete", "usage_unknown", "unavailable"):
            if reason == "unavailable":
                self.tree.rename(self.home / "missing")
            with (
                self.subTest(reason=reason),
                patch("autosweep.cli.busy_paths", return_value=set()) as busy,
                patch("autosweep.preview.inspect_files", return_value=(None, ())) as inspect,
                redirect_stdout(io.StringIO()) as out,
            ):
                if reason == "usage_unknown":
                    busy.side_effect = OSError
                elif reason == "incomplete":
                    inspect.side_effect = OSError
                code = main(["preview", "--json"])
                first, last = map(json.loads, out.getvalue().splitlines())
                self.assertEqual(first["status"], "managed")
                self.assertEqual(last["path"], str(second))
                self.assertIn(
                    ("keep", reason), [(i["action"], i["reason"]) for i in first["items"]]
                )
                self.assertEqual(code, 1)

    def test_running_executable_outside_cwd(self):
        server = self.tree / "server"
        shutil.copy2("/bin/sh", server)
        run(self.tree, "add", "server")
        run(self.tree, "commit", "-qm", "tracked executable")
        self.git("merge", "--no-ff", "-qm", "merge", "test")
        self.assertEqual(self.report()[0].action, "automatic")
        # Wait on an empty pipe. Only /proc/<pid>/exe should reveal the checkout path.
        with subprocess.Popen(
            ["server"], executable=server, cwd=self.home, stdin=subprocess.PIPE
        ) as process:
            try:
                proc = Path("/proc") / str(process.pid)
                with patch.object(Path, "iterdir", autospec=True, side_effect=self.proc_only(proc)):
                    busy = busy_paths()
                tree, branch = self.report(busy)
                self.assertIsNone(process.poll())
                self.assertEqual(tree.reason, "busy")
                self.assertEqual(branch.action, "keep")
            finally:
                process.terminate()

    @staticmethod
    def proc_only(proc):
        iterdir = Path.iterdir
        return lambda path: iter([proc]) if path == Path("/proc") else iterdir(path)

    def reserve(self, name):
        run(self.tree, "switch", "--detach", "-q")
        admin = Path(run(self.tree, "rev-parse", "--absolute-git-dir"))
        (admin / "rebase-merge").mkdir()
        (admin / "rebase-merge/head-name").write_text(f"refs/heads/{name}\n")

    def test_missing_detached_checkout_cannot_release_reserved_branch(self):
        self.reserve("test")
        self.tree.rename(self.home / "missing")
        tree, branch = self.report()
        self.assertEqual(tree.reason, "unavailable")
        self.assertEqual(branch.action, "keep")

    def test_rebase_reservation_preserves_unicode_space(self):
        name = "test\u3000"
        self.git("branch", name)
        self.reserve(name)
        repo = Repository.open(self.repo)
        rows = list(items(repo, self.policy(), set()))
        reasons = {i.branch: i.reason for i in rows if not i.path}
        self.assertEqual(reasons[name], "operation")
        self.assertEqual(reasons["test"], "unused")

    def test_branch_rename_during_scan(self):
        repo = Repository.open(self.repo)
        run(self.tree, "branch", "-m", "renamed")
        rows = list(items(repo, self.policy(), set()))
        self.assertNotIn("test", [r.branch for r in rows if not r.path])
        self.assertEqual(next(r for r in rows if r.path == str(self.tree)).reason, "incomplete")
