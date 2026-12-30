"""GitHub responses are fixtures. Only the disposable local Git repository is real."""

import json
import subprocess
from datetime import UTC, datetime
from unittest.mock import patch

from autosweep.git import InspectionError, Repository
from autosweep.policy import Policy, auto, keep
from autosweep.preview import items
from autosweep.settings import Rule, Settings

from .common import DAY, START, Sandbox

END = START + 3 * DAY
DUE = END + 7 * DAY


def stamp(when):
    return datetime.fromtimestamp(when, UTC).isoformat().replace("+00:00", "Z")


class TestPullEvidence(Sandbox):
    def setUp(self):
        super().setUp()
        self.head = self.new_work()
        self.git("remote", "add", "origin", "https://github.com/example/test.git")
        self.heads = {}
        self.track("main", self.tip)
        self.protected = set()
        self.related = {"totalCount": 0, "nodes": []}
        self.commit = {"oid": self.head, "associatedPullRequests": self.related}
        self.pr = {
            "id": "PR_1",
            "headRefName": "topic",
            "headRefOid": self.head,
            "headRepository": {"nameWithOwner": "example/test"},
            "isCrossRepository": False,
            "isDraft": False,
            "baseRefName": "main",
            "state": "CLOSED",
            "merged": False,
            "closedAt": stamp(END),
            "mergedAt": None,
            "mergeCommit": None,
            "commits": {"nodes": [{"commit": self.commit}]},
        }
        self.closed = {"totalCount": 1, "nodes": [self.pr]}
        self.opened = {"totalCount": 0}
        self.upstream_opened = {"totalCount": 0}

    def track(self, name, oid):
        self.heads[name] = oid
        self.git("update-ref", f"refs/remotes/origin/{name}", oid)

    def responses(self):
        pages = [
            [
                {"name": name, "protected": name in self.protected, "commit": {"sha": oid}}
                for name, oid in self.heads.items()
            ]
        ]
        fields = {
            "defaultBranchRef": {"name": "main", "target": {"oid": self.heads["main"]}},
            "o0": {"totalCount": 0},
            "p0": {"totalCount": 0, "nodes": []},
            "o1": self.opened,
            "p1": self.closed,
            "o2": self.upstream_opened,
            "p2": {"totalCount": 0, "nodes": []},
        }
        return [pages, {"data": {"repository": fields}}]

    def decide(self, now=DUE, cfg=None, responses=None):
        with patch("autosweep.github.api", side_effect=responses or self.responses()):
            policy = Policy(Repository.open(self.repo), cfg or Settings(), now, online=True)
            return policy.classify("topic")

    def merged(self, oid, base="main"):
        self.pr.update(
            state="MERGED",
            merged=True,
            mergedAt=stamp(END),
            mergeCommit={"oid": oid},
            baseRefName=base,
        )
        self.track(base, oid)

    def boundary(self):
        self.assertEqual(self.decide(DUE - 1), keep("grace"))
        self.assertEqual(self.decide(), auto("merged"))
        cfg = Settings()
        cfg.days["merged"] = 8
        self.assertEqual(self.decide(cfg=cfg), keep("grace"))

    def test_normal_merge_with_later_target_commit(self):
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=END)
        self.merged(self.git("rev-parse", "HEAD"))
        self.related.update(totalCount=1, nodes=[{"state": "MERGED", "id": "PR_1"}])
        self.git("commit", "--allow-empty", "-qm", "later", when=END + DAY)
        self.track("main", self.git("rev-parse", "HEAD"))
        self.boundary()

    def test_squash_merge_into_remote_protected_target(self):
        self.git("merge", "--squash", "-q", "topic")
        self.git("commit", "-qm", "squashed", when=END)
        result = self.git("rev-parse", "HEAD")
        self.assertNotEqual(self.head, result)
        self.merged(result, "integration")
        self.assertEqual(self.decide(), keep("other_base"))
        self.protected.add("integration")
        self.boundary()

    def test_rebased_merge_and_missing_result_on_current_target(self):
        self.git("commit", "--allow-empty", "-qm", "base advanced", when=END - 1)
        self.git("switch", "-q", "--detach", "topic")
        self.git("rebase", "-q", "main", when=END)
        result = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.assertNotEqual(self.head, result)
        self.merged(result)
        self.boundary()
        self.track("main", self.tip)
        self.assertEqual(self.decide(), keep("other_base"))

    def test_closed_immediate_only_with_matching_evidence(self):
        self.assertEqual(self.decide(END), auto("closed"))
        self.track("topic", self.head)
        self.assertEqual(self.decide(END), auto("closed"))
        self.assertEqual(self.decide(END - 1), keep("mismatch"))
        self.assertEqual(
            self.decide(cfg=Settings(rules=[Rule("branch", "topic")])), keep("protected")
        )
        self.protected.add("topic")
        self.assertEqual(self.decide(), keep("protected"))
        self.protected.clear()
        self.track("topic", self.tip)
        self.assertEqual(self.decide(), keep("mismatch"))

    def test_closed_cannot_override_a_retained_checkout(self):
        tree = self.home / "editing"
        self.git("worktree", "add", "-q", str(tree), "topic")
        (tree / "tracked").write_text("unsaved work")
        repo = Repository.open(self.repo)
        with patch("autosweep.github.api", side_effect=self.responses()):
            policy = Policy(repo, Settings(), END, online=True)
        self.assertEqual(policy.classify("topic"), auto("closed"))
        outcomes = [item.action for item in items(repo, policy, set()) if item.branch == "topic"]
        self.assertEqual(outcomes, ["keep", "keep"])

    def test_open_draft_replacement_and_reused_name(self):
        self.opened["totalCount"] = 1
        self.assertEqual(self.decide(), keep("open"))
        self.opened["totalCount"] = 0
        self.pr["isDraft"] = True
        self.assertEqual(self.decide(), keep("open"))
        self.pr["isDraft"] = False
        self.related.update(totalCount=1, nodes=[{"id": "PR_2", "state": "OPEN"}])
        self.assertEqual(self.decide(), keep("open"))
        self.related.update(totalCount=1, nodes=[{"id": "PR_2", "state": "MERGED"}])
        self.assertEqual(self.decide(), keep("mismatch"))
        self.related.update(totalCount=0, nodes=[])
        self.closed["totalCount"] = 2
        self.assertEqual(self.decide(), keep("mismatch"))

    def test_fork_and_conflicting_metadata(self):
        for change in (
            {"id": None},
            {"isCrossRepository": True},
            {"headRepository": {"nameWithOwner": "fork/test"}},
            {"headRepository": None},
            {"headRefName": "other"},
            {"headRefOid": self.tip},
            {"merged": True},
            {"mergedAt": stamp(END)},
            {"mergeCommit": {"oid": self.tip}},
            {"closedAt": "2023-11-18"},
            {"state": "UNKNOWN"},
            {"baseRefName": ""},
        ):
            with self.subTest(change=change), patch.dict(self.pr, change):
                self.assertEqual(self.decide().action, "keep")
        self.commit["oid"] = self.tip
        self.assertEqual(self.decide().action, "keep")

    def test_new_local_work_and_reuse_even_at_same_oid(self):
        self.git("switch", "-q", "topic")
        self.git("commit", "--allow-empty", "-qm", "new", when=END + 1)
        self.git("switch", "-q", "main")
        self.assertEqual(self.decide(), keep("mismatch"))
        self.git("branch", "-f", "topic", self.head, when=END + 2)
        self.assertEqual(self.decide(), keep("mismatch"))

    def test_merged_incomplete_or_conflicting_result(self):
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=END)
        self.merged(self.git("rev-parse", "HEAD"))
        for change in (
            {"mergeCommit": None},
            {"mergeCommit": {"oid": None}},
            {"mergeCommit": {"oid": []}},
            {"mergeCommit": {"oid": self.tip[:7]}},
            {"merged": False},
            {"closedAt": stamp(DUE + 1)},
            {"closedAt": stamp(END - 1)},
            {"mergedAt": None},
            {"mergedAt": stamp(DUE + 1)},
            {"headRefOid": self.tip},
        ):
            with self.subTest(change=change), patch.dict(self.pr, change):
                self.assertEqual(self.decide().action, "keep")
        self.opened["totalCount"] = 1
        self.assertEqual(self.decide(), keep("open"))

    def test_different_upstream_might_have_its_own_open_pr(self):
        self.track("replacement", self.head)
        self.git("branch", "--set-upstream-to=origin/replacement", "topic")
        self.assertEqual(self.decide(), keep("mismatch"))
        # No PR under the local name, but the actual source has an open PR.
        self.closed.update(totalCount=0, nodes=[])
        self.upstream_opened["totalCount"] = 1
        with patch("autosweep.github.api", side_effect=self.responses()) as call:
            policy = Policy(Repository.open(self.repo), Settings(), DUE, online=True)
        query = call.call_args.args[-1]
        self.assertIn('o2:pullRequests(headRefName:"replacement",states:OPEN', query)
        self.assertEqual(policy.classify("topic"), keep("open"))
        self.upstream_opened["totalCount"] = 0
        self.git("merge", "-q", "--no-ff", "topic", "-m", "merge", when=END)
        self.track("main", self.git("rev-parse", "HEAD"))
        # History still retains it; the tracking reflog cannot establish merge time.
        self.assertEqual(self.decide(), keep("unknown_date"))

    def test_same_named_tracking_ref_does_not_clear_different_source(self):
        self.heads["replacement"] = self.head
        self.git(
            "config", "remote.origin.fetch", "+refs/heads/replacement:refs/remotes/origin/topic"
        )
        self.git("update-ref", "refs/remotes/origin/topic", self.head)
        self.git("config", "branch.topic.remote", "origin")
        self.git("config", "branch.topic.merge", "refs/heads/replacement")
        self.assertEqual(self.decide(), keep("mismatch"))

    def test_local_reference_changes_during_lookup(self):
        with patch("autosweep.github.api", side_effect=self.responses()):
            policy = Policy(Repository.open(self.repo), Settings(), DUE, online=True)
        self.git("branch", "-f", "topic", self.tip, when=END - 1)
        self.assertEqual(policy.classify("topic"), keep("mismatch"))

    def test_reuse_in_same_second_as_close_is_ambiguous(self):
        self.git("branch", "-f", "topic", self.tip, when=END - 1)
        self.git("branch", "-f", "topic", self.head, when=END)
        self.assertEqual(self.decide(), keep("mismatch"))

    def test_failed_incomplete_and_stale_lookup(self):
        pages, graph = self.responses()
        for failure in (
            [InspectionError("offline")],
            [pages, InspectionError("timeout")],
            [pages, {**graph, "errors": [{"message": "partial"}]}],
            [pages, {"data": None}],
        ):
            self.assertEqual(self.decide(responses=failure), keep("github_error"))
        with patch.dict(self.closed, nodes=[]):
            self.assertEqual(self.decide().action, "keep")
        self.heads["main"] = self.head
        self.assertEqual(self.decide(), keep("stale"))

    def test_read_only_commands_and_unchanged_checkout(self):
        def snapshot():
            return {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}

        before = snapshot()
        run = subprocess.run
        fixtures = iter(self.responses())
        commands = []

        def inspect(args, **kwargs):
            if args[0] == "gh":
                commands.append(args)
                return subprocess.CompletedProcess(args, 0, json.dumps(next(fixtures)).encode())
            self.assertEqual(args[0], "git")
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            command = next(a for a in args[1:] if a != "-c" and "=" not in a)
            self.assertIn(
                command,
                {
                    "worktree",
                    "rev-parse",
                    "remote",
                    "for-each-ref",
                    "reflog",
                    "merge-base",
                },
            )
            if command in ("worktree", "remote", "reflog"):
                self.assertIn(
                    args[args.index(command) + 1 :],
                    (
                        [],
                        ["get-url", "--all", "--", "origin"],
                        ["list", "--porcelain", "-z"],
                        ["show", "-2", "--date=unix", "--format=%gD%x00%gs", "refs/heads/topic"],
                    ),
                )
            return run(args, **kwargs)

        with patch("subprocess.run", side_effect=inspect):
            policy = Policy(Repository.open(self.repo), Settings(), DUE, online=True)
            self.assertEqual(policy.classify("topic"), auto("closed"))
        rest, graph = commands
        prefix = ["gh", "api", "--hostname", "github.com"]
        self.assertEqual(
            rest, prefix + ["repos/example/test/branches?per_page=100", "--paginate", "--slurp"]
        )
        self.assertEqual(
            graph[:-1], prefix + ["graphql", "-f", "owner=example", "-f", "name=test", "-f"]
        )
        self.assertTrue(graph[-1].startswith("query=query("))
        self.assertNotIn("mutation", graph[-1])
        self.assertEqual(snapshot(), before)
