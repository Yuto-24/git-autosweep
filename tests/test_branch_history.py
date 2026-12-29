import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from autosweep.cli import main
from autosweep.git import Repository
from autosweep.github import GitHub, Pull
from autosweep.policy import Policy, auto, keep, review
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox, create, run


class TestBranchHistory(Sandbox):
    def at(self, when, cfg=None):
        return Policy(Repository.open(self.repo), cfg or Settings(), when)

    def boundary(self, name, when, before, after, cfg=None):
        self.assertEqual(self.at(when - 1, cfg).classify(name), before)
        self.assertEqual(self.at(when, cfg).classify(name), after)

    def test_unused_uses_creation_not_old_commit_or_name(self):
        self.git("branch", "topic", when=START + 50 * DAY)
        self.boundary("topic", START + 57 * DAY, keep("grace"), auto("unused"))
        cfg = Settings()
        cfg.days["unused"] = 1
        self.boundary("topic", START + 51 * DAY, keep("grace"), auto("unused"), cfg)

    def test_merge_and_reused_name_with_new_tip(self):
        self.new_work()
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        self.boundary("topic", START + 9 * DAY, keep("grace"), auto("merged"))
        self.git("branch", "-m", "topic", "old", when=START + 10 * DAY)
        self.git("switch", "-qc", "topic", when=START + 11 * DAY)
        (self.repo / "tracked").write_text("next")
        self.git("commit", "-qam", "new", when=START + 12 * DAY)
        self.git("switch", "-q", "main")
        self.boundary("topic", START + 102 * DAY, keep("unique"), review("inactive"))

    def test_reused_name_moved_to_old_merged_oid_is_not_a_new_merge(self):
        old = self.new_work()
        self.git("merge", "-q", "--ff-only", "topic", "-m", "ignored", when=START + 2 * DAY)
        self.boundary("topic", START + 9 * DAY, keep("grace"), auto("merged"))
        self.git("branch", "-m", "topic", "previous", when=START + 10 * DAY)
        self.git("branch", "topic", self.tip, when=START + 11 * DAY)
        self.git("update-ref", "refs/heads/topic", old, when=START + 12 * DAY)
        self.assertEqual(self.policy(100).classify("topic"), keep("unknown_date"))

    def test_rename_cannot_hide_when_a_reused_branch_acquired_its_tip(self):
        self.new_work()
        self.git("branch", "spare")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("branch", "-m", "topic", "previous", when=START + 3 * DAY)
        self.git("branch", "-f", "spare", "main", when=START + 4 * DAY)
        self.git("branch", "-m", "spare", "topic", when=START + 5 * DAY)
        self.assertEqual(self.policy(100).classify("topic"), keep("unknown_date"))

    def test_work_after_integration_of_the_creation_commit(self):
        self.new_work()
        self.git("branch", "followup", "topic", when=START + 2 * DAY)
        self.git("switch", "-qc", "develop")
        self.git("merge", "-q", "--ff-only", "followup", when=START + 3 * DAY)
        self.boundary("followup", START + 10 * DAY, keep("grace"), auto("merged"))
        self.git("switch", "-q", "followup")
        (self.repo / "tracked").write_text("more")
        self.git("commit", "-qam", "more", when=START + 4 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 5 * DAY)
        self.assertEqual(self.policy(100).classify("followup"), keep("unique"))

    def test_work_after_fast_forward_to_descendant_stays_kept(self):
        fork = self.new_work()
        self.git("branch", "followup", "topic", when=START + 2 * DAY)
        self.git("switch", "-q", "topic")
        self.git("commit", "--allow-empty", "-qm", "descendant", when=START + 3 * DAY)
        self.git("switch", "-qc", "develop", "main")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 4 * DAY)
        self.git("commit", "--allow-empty", "-qm", "later", when=START + 5 * DAY)
        self.git("switch", "-q", "followup")
        (self.repo / "tracked").write_text("post-merge work")
        self.git("commit", "-qam", "more", when=START + 6 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 7 * DAY)
        policy = self.policy(37)
        self.assertEqual(policy.classify("followup"), keep("unique"))
        self.assertEqual(list(policy.integrations(fork)), [START + 4 * DAY])

    def test_pull_fast_forward_also_protects_followup_work(self):
        self.new_work()
        self.git("branch", "followup", "topic", when=START + 2 * DAY)
        self.git("switch", "-q", "topic")
        self.git("commit", "--allow-empty", "-qm", "descendant", when=START + 3 * DAY)
        self.git("branch", "develop", "main")
        # Model a pull reflog locally, without contacting a remote.
        self.git(
            "update-ref",
            "-m",
            "pull --ff-only . topic: Fast-forward",
            "refs/heads/develop",
            "topic",
            when=START + 4 * DAY,
        )
        self.git("switch", "-q", "followup")
        (self.repo / "tracked").write_text("later")
        self.git("commit", "-qam", "later", when=START + 5 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 6 * DAY)
        self.git("branch", "-m", "renamed", when=START + 7 * DAY)
        self.assertEqual(self.policy(40).classify("renamed"), keep("unique"))

    def test_earlier_protected_merge_does_not_hide_later_integration(self):
        self.new_work()
        self.git("switch", "-qc", "develop")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("branch", "followup", when=START + 3 * DAY)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", "followup", when=START + 4 * DAY)
        self.git("switch", "-q", "followup")
        (self.repo / "tracked").write_text("more")
        self.git("commit", "-qam", "more", when=START + 5 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 6 * DAY)
        self.assertEqual(self.policy(100).classify("followup"), keep("unique"))

    def test_later_merge_of_previous_base_does_not_hide_completed_undo(self):
        self.new_work()
        self.git("switch", "-qc", "followup", "topic", when=START + 2 * DAY)
        (self.repo / "tracked").write_text("more")
        self.git("commit", "-qam", "more", when=START + 3 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 4 * DAY)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 5 * DAY)
        self.boundary("followup", START + 34 * DAY, keep("grace"), auto("undone"))

    def test_rename_alone_preserves_verified_merge(self):
        self.new_work()
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("branch", "-m", "topic", "renamed", when=START + 3 * DAY)
        self.boundary("renamed", START + 9 * DAY, keep("grace"), auto("merged"))

    def test_merge_with_expired_target_reflog_keeps_followup_work(self):
        self.new_work()
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        self.git("switch", "-q", "topic")
        (self.repo / "tracked").write_text("more")
        self.git("commit", "-qam", "more", when=START + 3 * DAY)
        self.git("reflog", "expire", "--expire=all", "refs/heads/main")
        self.assertEqual(self.policy(100).classify("topic").action, "keep")

    def test_updating_from_main_is_not_integration_into_main(self):
        self.git("branch", "topic")
        self.git("commit", "--allow-empty", "-qm", "base", when=START + DAY)
        self.git("switch", "-q", "topic")
        self.git("merge", "-q", "--ff-only", "main", when=START + 2 * DAY)
        (self.repo / "tracked").write_text("unique")
        self.git("commit", "-qam", "work", when=START + 3 * DAY)
        self.boundary("topic", START + 93 * DAY, keep("unique"), review("inactive"))

    def test_missing_upstream_does_not_override_temporary_merge(self):
        tip = self.new_work()
        self.git("remote", "add", "origin", "https://example.invalid/project")
        ref = "refs/remotes/origin/topic"
        self.git("update-ref", ref, tip)
        self.git("branch", "--set-upstream-to=origin/topic", "topic")
        self.git("switch", "-qc", "experiment")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("update-ref", "-d", ref)
        self.assertEqual(self.policy(100).classify("topic"), keep("unique"))

    def test_additional_work_after_merge_stays_kept(self):
        self.new_work()
        self.git("merge", "-q", "--ff-only", "topic", when=START + 2 * DAY)
        self.git("switch", "-q", "topic")
        self.git("commit", "--allow-empty", "-qm", "later", when=START + 3 * DAY)
        self.git("switch", "-q", "main")
        self.assertEqual(self.policy(100).classify("topic"), keep("unique"))

    def test_temporary_merge_even_after_inactivity(self):
        self.new_work()
        for name, option in (("experiment", "--no-ff"), ("trial", "--ff-only")):
            self.git("switch", "-qc", name, "main")
            self.git("merge", "-q", option, "topic", "-m", "merge", when=START + 5 * DAY)
            self.assertEqual(self.policy(100).classify("topic"), keep("unique"))
            self.git("switch", "-q", "main")
            self.git("branch", "-f", name, "main", when=START + 6 * DAY)

    def test_custom_protected_fast_forward_and_expiry(self):
        self.new_work()
        self.git("switch", "-qc", "delivery/test")
        self.git("merge", "-q", "--ff-only", "topic", when=START + 3 * DAY)
        cfg = Settings(rules=[Rule("branch", "delivery/*", START + 11 * DAY)])
        self.boundary("topic", START + 10 * DAY, keep("grace"), auto("merged"), cfg)
        self.assertEqual(self.policy(11, cfg).classify("topic"), keep("unique"))

    def test_fully_undone_uses_own_protected_fork_and_last_change(self):
        self.git("switch", "-qc", "develop")
        (self.repo / "tracked").write_text("protected")
        self.git("commit", "-qam", "base")
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 3 * DAY)
        self.git("switch", "-q", "develop")
        (self.repo / "tracked").write_text("unrelated")
        self.git("commit", "-qam", "other", when=START + 5 * DAY)
        self.boundary("topic", START + 33 * DAY, keep("grace"), auto("undone"))
        cfg = Settings()
        cfg.days["undone"] = 2
        self.boundary("topic", START + 5 * DAY, keep("grace"), auto("undone"), cfg)

    def test_empty_commit_or_imported_revert_is_not_a_proven_undo(self):
        self.git("switch", "-qc", "empty")
        self.git("commit", "--allow-empty", "-qm", "empty", when=START + DAY)
        self.git("switch", "-q", "main")
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        self.git("branch", "copy", when=START + 3 * DAY)
        for branch in ("empty", "copy"):
            self.assertEqual(self.policy(45).classify(branch).action, "keep")

    def test_undo_grace_ignores_only_same_oid_renames(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("branch", "-m", "first", when=START + 2 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 3 * DAY)
        self.git("branch", "-m", "second", when=START + 4 * DAY)
        self.git("branch", "-m", "renamed", when=START + 5 * DAY)
        self.git("branch", "-c", "renamed", "copy", when=START + 6 * DAY)
        self.boundary("renamed", START + 33 * DAY, keep("grace"), auto("undone"))
        self.assertEqual(self.policy(40).classify("copy"), keep("incomplete"))

    def test_renamed_undo_merged_via_descendant_into_temporary_branch(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        self.git("branch", "-m", "renamed", when=START + 3 * DAY)
        self.git("switch", "-qc", "bundle", when=START + 4 * DAY)
        self.git("commit", "--allow-empty", "-qm", "extra", when=START + 5 * DAY)
        self.git("switch", "-qc", "experiment", "main", when=START + 6 * DAY)
        self.git("merge", "-q", "--ff-only", "bundle", when=START + 7 * DAY)
        self.assertEqual(self.policy(40).classify("renamed"), keep("unique"))

    def test_missing_undo_entry_never_qualifies(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        self.git("reflog", "delete", "refs/heads/topic@{1}")
        self.assertEqual(self.policy(100).classify("topic"), keep("incomplete"))

    def test_partial_revert_preserves_unique_work(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        (self.repo / "tracked").write_text("next")
        self.git("commit", "-qam", "next", when=START + 2 * DAY)
        self.git("revert", "--no-edit", "HEAD", when=START + 3 * DAY)
        self.boundary("topic", START + 93 * DAY, keep("unique"), review("inactive"))

    def github_alias(self, tip):
        self.git("remote", "add", "origin", "https://github.com/example/test")
        self.git("config", "remote.origin.fetch", "+refs/heads/work:refs/remotes/origin/alias")
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("update-ref", "refs/remotes/origin/alias", tip)
        self.git("branch", "--set-upstream-to=origin/alias", "topic")
        return Repository.open(self.repo)

    def test_github_upstream_uses_remote_branch_not_tracking_alias(self):
        self.git("commit", "--allow-empty", "-qm", "base")
        tip = self.new_work()
        repo = self.github_alias(tip)
        for branch, expected in (("work", keep("unique")), ("alias", review("gone"))):
            heads = {"main": self.git("rev-parse", "main"), branch: tip}
            hub = GitHub("main", heads, {"main"}, {})
            with self.subTest(branch=branch), patch("autosweep.github.lookup", return_value=hub):
                policy = Policy(repo, Settings(), START + 3 * DAY, online=True)
                self.assertEqual(policy.classify("topic"), expected)

    def test_remote_head_outside_pr_lookup_cannot_authorize_undo(self):
        self.git("commit", "--allow-empty", "-qm", "base")
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        tip = self.git("rev-parse", "topic")
        repo = self.github_alias(tip)
        heads = {"main": self.git("rev-parse", "main"), "work": tip}
        hub = GitHub("main", heads, {"main"}, {})
        with patch("autosweep.github.lookup", return_value=hub):

            def classify():
                return Policy(repo, Settings(), START + 40 * DAY, online=True).classify("topic")

            self.assertEqual(classify(), keep("incomplete"))
            self.git("branch", "work", "topic", when=START + 3 * DAY)
            hub.pulls["work"] = Pull("open", "", "", 0)
            self.assertEqual(classify().action, "keep")
            hub.pulls.clear()
            self.assertEqual(classify(), auto("undone"))

    def test_missing_tracking_ref_with_different_name_is_review_only(self):
        tip = self.new_work()
        self.git("remote", "add", "origin", "https://example.invalid/project")
        ref = "refs/remotes/origin/elsewhere"
        self.git("update-ref", ref, tip)
        self.git("branch", "--set-upstream-to=origin/elsewhere", "topic")
        self.assertEqual(self.policy(3).classify("topic"), keep("unique"))
        self.git("update-ref", "-d", ref)
        self.assertEqual(self.policy(3).classify("topic"), review("gone"))
        self.assertEqual(self.policy(100).classify("topic"), review("gone"))

    def test_discard_needs_exact_tip_and_cannot_override_protection(self):
        tip = self.new_work()
        policy = self.policy(1)
        policy.discard = ("topic", tip)
        self.assertEqual(policy.classify("topic"), auto("discarded"))
        protected = self.policy(1, Settings(rules=[Rule("branch", "topic")]))
        protected.discard = ("topic", tip)
        self.assertEqual(protected.classify("topic"), keep("protected"))
        self.git("branch", "-m", "topic", "old")
        self.git("branch", "topic", when=START + 2 * DAY)
        reused = self.policy(100)
        reused.discard = ("topic", tip)
        self.assertEqual(reused.classify("topic"), keep("incomplete"))
        self.assertEqual(policy.classify("topic"), keep("incomplete"))

    def test_discard_preview_scoped_to_one_clone_and_one_call(self):
        self.new_work()
        other = create(self.home / "other")
        run(other, "switch", "-qc", "topic")
        (other / "tracked").write_text("change")
        run(other, "commit", "-qam", "work", when=START + DAY)
        run(other, "switch", "-q", "main")
        tip = self.git("rev-parse", "topic")
        self.assertEqual(tip, run(other, "rev-parse", "topic"))
        main(["setup", "explicit", str(self.repo), str(other)])
        before = self.git("show-ref")

        def preview(*extra):
            with (
                redirect_stdout(io.StringIO()) as out,
                patch("autosweep.cli.time.time", return_value=START + DAY),
            ):
                self.assertEqual(main(["preview", "--json", *extra]), 0)
            return [
                item["reason"]
                for row in out.getvalue().splitlines()
                for item in json.loads(row)["items"]
                if item["branch"] == "topic"
            ]

        self.assertEqual(
            preview("--discard", str(self.repo), "topic", tip), ["discarded", "unique"]
        )
        self.assertEqual(preview(), ["unique", "unique"])
        self.assertEqual(self.git("show-ref"), before)

    def test_missing_future_or_stale_branch_evidence(self):
        self.git("branch", "future", when=START + 3 * DAY)
        self.assertEqual(self.policy(2).classify("future"), keep("incomplete"))
        tip = self.new_work()
        self.git("branch", "stale")
        self.git("update-ref", "refs/heads/stale", tip, when=START + DAY)
        self.git("reflog", "delete", "refs/heads/stale@{0}")
        self.assertEqual(self.policy(100).classify("stale"), keep("incomplete"))
        self.git("reflog", "expire", "--expire=all", "refs/heads/topic")
        self.assertEqual(self.policy(100).classify("topic"), keep("incomplete"))
