from unittest.mock import patch

from autosweep.git import InspectionError, Remote, Repository
from autosweep.github import GitHub, Pull, lookup
from autosweep.policy import Policy, auto, keep, review
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox


class TestBranches(Sandbox):
    def test_creation_and_protection(self):
        for b in ("temp", "release/candidate", "wip/feature", "staging"):
            self.git("branch", b)
        cfg = Settings(rules=[Rule("branch", "wip/*")])
        self.assertEqual(self.policy(6).classify("temp"), keep("grace"))
        policy = self.policy(7, cfg)
        self.assertEqual(policy.classify("temp"), auto("unused"))
        for b in ("release/candidate", "wip/feature", "staging", "main"):
            self.assertEqual(policy.classify(b), keep("protected"))

    def test_direct_merge_boundary(self):
        self.new_work()
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 3 * DAY)
        self.assertEqual(self.policy(9).classify("topic"), keep("grace"))
        self.assertEqual(self.policy(10).classify("topic"), auto("merged"))

    def test_develop_and_temporary_targets(self):
        self.new_work()
        self.git("switch", "-qc", "experiment")
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        self.assertEqual(self.policy(10).classify("topic"), keep("unique"))
        self.git("branch", "develop")
        self.assertEqual(self.policy(10).classify("topic"), auto("merged"))

    def test_unique_never_automatically_deleted_by_age(self):
        self.new_work()
        self.assertEqual(self.policy(90).classify("topic"), keep("unique"))
        self.assertEqual(self.policy(91).classify("topic"), review("inactive"))

    def test_reverted(self):
        self.new_work()
        self.git("switch", "-q", "topic")
        self.git("revert", "--no-edit", "HEAD", when=START + 2 * DAY)
        self.git("switch", "-q", "main")
        self.assertEqual(self.policy(31).classify("topic"), keep("grace"))
        self.assertEqual(self.policy(32).classify("topic"), auto("undone"))

    def test_pr_evidence(self):
        tip = self.new_work()
        self.git("remote", "add", "origin", "git@github.com:example/test.git")
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        repo = Repository.open(self.repo)
        self.assertEqual(Policy(repo, Settings(), START).classify("topic"), keep("github_offline"))
        for state, head, expected in [
            ("closed", tip, auto("closed")),
            ("closed", self.tip, keep("mismatch")),
            ("open", tip, keep("open")),
            ("merged", tip, auto("merged")),
            ("ambiguous", tip, keep("mismatch")),
        ]:
            hub = GitHub(
                "main",
                {"main": self.tip},
                {"main"},
                {"topic": Pull(state, head, "main", START + DAY * 2, self.tip)},
            )
            with patch("autosweep.github.lookup", return_value=hub):
                outcome = Policy(repo, Settings(), START + DAY * 10, True).classify("topic")
                self.assertEqual(outcome, expected)

    def test_api_fork_and_replacement(self):
        remote = Remote("origin", "github.com", "example/test")
        for count, expected in ((0, "ambiguous"), (1, "open")):
            data = {
                "defaultBranchRef": {"name": "main", "target": {"oid": self.tip}},
                "o0": {"totalCount": count},
                "p0": {"nodes": [{"headRefName": "test", "isCrossRepository": True}]},
            }
            pages = [[{"name": "main", "protected": True, "commit": {"sha": self.tip}}]]
            with patch("autosweep.github.api", side_effect=[pages, {"data": {"repository": data}}]):
                self.assertEqual(lookup(remote, ["test"]).pulls["test"].state, expected)
        with patch("autosweep.github.api", return_value=[]), self.assertRaises(InspectionError):
            lookup(remote, ["test"])

    def test_configured_merge_target_expires_locally_and_on_github(self):
        tip = self.new_work()
        self.git("switch", "-qc", "integration")
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        merged = self.git("rev-parse", "HEAD")
        cfg = Settings(rules=[Rule("branch", "integration", START + 11 * DAY)])
        with self.subTest("local"):
            self.assertEqual(self.policy(10, cfg).classify("topic"), auto("merged"))
            self.assertEqual(self.policy(11, cfg).classify("topic"), keep("unique"))

        self.git("remote", "add", "origin", "https://github.com/example/test")
        heads = {"main": self.tip, "integration": merged}
        for name, oid in heads.items():
            self.git("update-ref", f"refs/remotes/origin/{name}", oid)
        pr = Pull("merged", tip, "integration", START + 2 * DAY, merged)
        hub = GitHub("main", heads, {"main"}, {"topic": pr})
        repo = Repository.open(self.repo)
        with patch("autosweep.github.lookup", return_value=hub):
            active = Policy(repo, cfg, START + 10 * DAY, True)
            expired = Policy(repo, cfg, START + 11 * DAY, True)
            self.assertEqual(active.classify("topic"), auto("merged"))
            self.assertEqual(expired.classify("topic"), keep("other_base"))

    def test_fast_forward_of_earlier_merge_starts_new_grace_period(self):
        self.new_work()
        self.git("switch", "-qc", "experiment")
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", "experiment", when=START + 20 * DAY)
        self.git("commit", "--allow-empty", "-qm", "later", when=START + 21 * DAY)
        self.assertEqual(self.policy(26).classify("topic"), keep("grace"))
        self.assertEqual(self.policy(27).classify("topic"), auto("merged"))

    def test_missing_target_reflog_keeps_merged_branch(self):
        self.new_work()
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=START + 2 * DAY)
        self.git("reflog", "expire", "--expire=all", "refs/heads/main")
        self.assertEqual(self.policy(30).classify("topic"), keep("unknown_date"))

    def test_direct_fast_forward_uses_target_reflog(self):
        self.new_work()
        self.git("merge", "--ff-only", "-q", "topic", when=START + 20 * DAY)
        self.assertEqual(self.policy(26).classify("topic"), keep("grace"))
        self.assertEqual(self.policy(27).classify("topic"), auto("merged"))
