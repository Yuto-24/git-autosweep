import io
import json
import os
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from autosweep.cli import main
from autosweep.git import Repository
from autosweep.policy import Policy
from autosweep.preview import items
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox, run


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
