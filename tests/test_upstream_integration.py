"""Exercise the history/PR boundary with disposable repos and GitHub fixtures."""

import io
import json
import os
from contextlib import redirect_stdout
from unittest.mock import patch

from autosweep.cli import main
from autosweep.git import Repository
from autosweep.github import GitHub, Pull
from autosweep.policy import Policy, auto, keep, review
from autosweep.preview import items
from autosweep.settings import Settings

from .common import DAY, START, Sandbox


class TestUpstreamIntegration(Sandbox):
    def setUp(self):
        super().setUp()
        self.git("commit", "--allow-empty", "-qm", "base advanced")

    def upstream(self, tip):
        self.git("remote", "add", "origin", "https://github.com/example/test.git")
        self.git("config", "remote.origin.fetch", "+refs/heads/work:refs/remotes/origin/alias")
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        self.git(
            "update-ref",
            "-m",
            "merge topic: Fast-forward",
            "refs/remotes/origin/main",
            "main",
            when=START + 3 * DAY,
        )
        self.git("update-ref", "refs/remotes/origin/alias", tip)
        self.git("branch", "--set-upstream-to=origin/alias", "topic")
        self.hub = GitHub(
            "main", {"main": self.git("rev-parse", "main"), "work": tip}, {"main"}, {}
        )

    def decide(self, discard=False, age=40):
        with patch("autosweep.github.lookup", return_value=self.hub):
            policy = Policy(Repository.open(self.repo), Settings(), START + age * DAY, online=True)
        if discard:
            policy.discard = ("topic", self.git("rev-parse", "topic"))
        return policy.classify("topic")

    def automatic_requires_upstream_evidence(self, reason, discard=False):
        tip = self.git("rev-parse", "topic")
        self.upstream(tip)
        self.assertEqual(self.decide(discard), keep("incomplete"))
        # The server inventory, not the local tracking alias, proves absence.
        self.hub.heads.pop("work")
        self.assertEqual(self.decide(discard), review("gone"))
        self.hub.heads["work"] = tip
        self.git("branch", "work", "topic", when=START + 4 * DAY)
        for state in ("open", "closed", "merged", "ambiguous"):
            with self.subTest(reason=reason, upstream_pr=state):
                self.hub.pulls["work"] = Pull(state, tip, "main", START + 5 * DAY, tip)
                expected = keep("open") if state == "open" else keep("incomplete")
                self.assertEqual(self.decide(discard), expected)
        self.hub.pulls.clear()
        self.assertEqual(self.decide(discard), auto(reason))

    def test_unused_requires_upstream_evidence(self):
        self.git("branch", "topic", when=START + 4 * DAY)
        self.automatic_requires_upstream_evidence("unused")

    def test_direct_merge_requires_upstream_evidence(self):
        self.new_work()
        self.git("merge", "-q", "--ff-only", "topic", when=START + 3 * DAY)
        self.automatic_requires_upstream_evidence("merged")

    def test_undo_requires_upstream_evidence(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        self.git("switch", "-q", "main")
        self.automatic_requires_upstream_evidence("undone")

    def test_explicit_discard_requires_upstream_evidence(self):
        self.new_work()
        self.automatic_requires_upstream_evidence("discarded", discard=True)

    def test_local_pr_cannot_clear_another_upstream(self):
        tip = self.new_work()
        self.upstream(tip)
        for state, expected in (
            ("open", keep("open")),
            ("closed", keep("mismatch")),
            ("merged", keep("mismatch")),
            ("ambiguous", keep("mismatch")),
        ):
            self.hub.pulls["topic"] = Pull(state, tip, "main", START + 3 * DAY, tip)
            for discard in (False, True):
                with self.subTest(state=state, discard=discard):
                    self.assertEqual(self.decide(discard), expected)

    def test_local_upstream_cannot_bypass_pr_protection(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        tip = self.git("rev-parse", "topic")
        self.git("switch", "-q", "main")
        self.upstream(tip)
        self.git("branch", "work", "topic")
        self.git("branch", "--set-upstream-to=work", "topic")
        for opened in (False, True):
            self.hub.pulls = {"work": Pull("open", "", "", 0)} if opened else {}
            for discard in (False, True):
                with self.subTest(opened=opened, discard=discard):
                    self.assertEqual(self.decide(discard), keep("incomplete"))

    def test_known_upstream_pr_outranks_inactivity_and_missing_head(self):
        tip = self.new_work()
        self.upstream(tip)
        self.git("branch", "work", "topic")
        for present in (True, False):
            if not present:
                self.hub.heads.pop("work")
            for state in ("open", "closed", "merged", "ambiguous"):
                self.hub.pulls["work"] = Pull(state, tip, "main", START + 3 * DAY, tip)
                for age in (40, 100):
                    with self.subTest(present=present, state=state, age=age):
                        expected = keep("open") if state == "open" else keep("incomplete")
                        self.assertEqual(self.decide(age=age), expected)

    def idle_worktree(self):
        tree = self.home / "idle"
        self.git("worktree", "add", "-q", str(tree), "topic", when=START + 4 * DAY)
        os.utime(tree, (START + 4 * DAY, START + 4 * DAY))
        return tree

    def upstream_preview(self, tree):
        def lookup(remote, names):
            self.assertEqual(remote.name, "origin")
            return GitHub(
                self.hub.default,
                self.hub.heads,
                self.hub.protected,
                {name: pr for name, pr in self.hub.pulls.items() if name in names},
            )

        repo = Repository.open(self.repo)
        with patch("autosweep.github.lookup", side_effect=lookup) as call:
            policy = Policy(repo, Settings(), START + 100 * DAY, online=True)
        outcome = next(item for item in items(repo, policy, set()) if item.path == str(tree))
        return outcome, call.call_args.args[1]

    def test_upstream_source_pr_protects_idle_worktree(self):
        tip = self.new_work()
        self.upstream(tip)
        tree = self.idle_worktree()
        for state, reason in (("open", "open"), ("closed", "incomplete")):
            with self.subTest(state=state):
                self.hub.pulls["work"] = Pull(state, tip, "main", START + 5 * DAY, tip)
                outcome, names = self.upstream_preview(tree)
                self.assertEqual((outcome.action, outcome.reason), ("keep", reason))
                self.assertIn("work", names)
                self.assertNotIn("alias", names)
                self.assertEqual(len(names), len(set(names)))

    def test_changed_source_refspec_invalidates_upstream_lookup(self):
        tip = self.new_work()
        self.upstream(tip)
        with patch("autosweep.github.lookup", return_value=self.hub):
            policy = Policy(Repository.open(self.repo), Settings(), START + 100 * DAY, online=True)
        self.git("config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/alias")
        self.git("config", "branch.topic.merge", "refs/heads/other")
        self.assertEqual(policy.classify("topic"), keep("incomplete"))

    def test_temporary_merge_cannot_hide_upstream_pr(self):
        tip = self.new_work()
        self.git("switch", "-qc", "temporary")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("switch", "-q", "main")
        self.upstream(tip)
        self.git("branch", "work", "topic")  # Already in the local-name lookup.
        tree = self.idle_worktree()
        self.hub.pulls["work"] = Pull("open", tip, "main", START + 5 * DAY, tip)
        outcome, _ = self.upstream_preview(tree)
        self.assertEqual((outcome.action, outcome.reason), ("keep", "open"))
        self.hub.pulls.clear()
        self.hub.heads.pop("work")
        self.assertEqual(self.decide(age=100), keep("unique"))

    def test_unknown_protected_integration_cannot_hide_upstream_pr(self):
        tip = self.new_work()
        self.upstream(tip)
        self.git("reflog", "expire", "--expire=all", "refs/remotes/origin/main")
        self.git("branch", "work", "topic")
        tree = self.idle_worktree()
        for state, reason in (("open", "open"), ("merged", "incomplete")):
            with self.subTest(state=state):
                self.hub.pulls["work"] = Pull(state, tip, "main", START + 5 * DAY, tip)
                outcome, _ = self.upstream_preview(tree)
                self.assertEqual((outcome.action, outcome.reason), ("keep", reason))
        self.hub.pulls.clear()
        self.hub.heads.pop("work")
        self.assertEqual(self.decide(age=100), keep("unique"))

    def test_preview_reports_upstream_and_preserves_repository(self):
        tip = self.new_work()
        self.upstream(tip)
        main(["setup", "explicit", str(self.repo)])

        def snapshot():
            return {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}

        before = snapshot()
        for present, discard, expected, status in (
            (True, False, keep("unique"), 0),
            (False, False, review("gone"), 0),
            (True, True, keep("incomplete"), 1),
        ):
            self.hub.heads = {
                "main": self.git("rev-parse", "main"),
                **({"work": tip} if present else {}),
            }
            extra = ["--discard", str(self.repo), "topic", tip] if discard else []
            with (
                self.subTest(present=present, discard=discard),
                patch("autosweep.github.lookup", return_value=self.hub),
                patch("autosweep.cli.time.time", return_value=START + 3 * DAY),
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(
                    main(["--lang", "ja", "preview", "--github", "--json", *extra]), status
                )
                report = json.loads(out.getvalue())
                item = next(i for i in report["items"] if i["branch"] == "topic")
                self.assertEqual(
                    (item["action"], item["reason"]), (expected.action, expected.reason)
                )
                self.assertEqual(snapshot(), before)
