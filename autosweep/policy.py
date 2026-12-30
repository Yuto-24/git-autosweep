"""Branch classification. A classification is not a deletion permit."""

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

from . import github
from .git import InspectionError, Repository, git
from .settings import PROTECTED, Settings


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str


def keep(reason):
    return Decision("keep", reason)


def auto(reason):
    return Decision("automatic", reason)


def review(reason):
    return Decision("review", reason)


def refs(path, prefix):
    raw = git(
        path,
        "for-each-ref",
        "--format=%(refname:strip=2)%00%(objectname)%00%(upstream)%00%(symref)",
        prefix,
    )
    return {
        key: (tip, upstream)
        for key, tip, upstream, sym in (row.split("\0") for row in raw.splitlines())
        if not sym
    }


def latest(path, ref):
    text = git(path, "reflog", "show", "-2", "--date=unix", "--format=%gD%x00%gs", ref)
    lines = text.splitlines()
    if not lines:
        raise InspectionError("no reflog")
    selector, message = lines[0].split("\0", 1)
    timestamp = int(selector.rsplit("@{", 1)[1].removesuffix("}"))
    return timestamp, len(lines) == 1 and message.startswith("branch: Created from ")


def ancestor(path, older, newer):
    # Use output, not the exit code alone. An inconclusive merge-base must
    # not be confused with a successful ancestry check.
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", x) for x in (older, newer)):
        raise InspectionError("invalid commit id")
    return git(path, "merge-base", older, newer, allowed=(0, 1)) == older


def fast_forward(message):
    if message == "pull: Fast-forward":
        return True
    return message.startswith(("merge ", "pull ")) and message.endswith(
        (": Fast-forward", ": Fast-forward (no commit created; -m option ignored)")
    )


class Policy:
    def __init__(self, repo: Repository, cfg: Settings, now: int, online=False):
        self.cfg, self.now, self.path = cfg, now, repo.path
        self.branches = refs(repo.path, "refs/heads")
        self.targets = {
            name: tip for name, (tip, _) in self.branches.items() if self.protected_name(name)
        }
        self.default = next((n for n in ("main", "master", "trunk") if n in self.branches), None)
        self.hub = None
        self.remote = None
        self.remote_default = None
        self.problem = None
        self.discard: tuple[str, str] | None = None
        self._merges = {}
        self._reflogs = {}
        self._upstream_sources = {}
        if repo.remotes:
            if len(repo.remotes) != 1:
                self.problem = "multiple_remotes"
                return
            self.remote = repo.remotes[0]
            if self.remote.host == "github.com":
                if not online:
                    self.problem = "github_offline"
                    return
                names = dict.fromkeys(self.branches)
                for branch, (_, upstream) in self.branches.items():
                    if not upstream:
                        continue
                    try:
                        source = self.upstream_source(branch, upstream)
                    except (InspectionError, ValueError, OSError):
                        continue  # Unresolved upstreams cannot authorize a candidate.
                    self._upstream_sources[branch] = source
                    if source is not None:
                        names[source] = None
                try:
                    self.hub = github.lookup(self.remote, list(names))
                except InspectionError:
                    self.problem = "github_error"
                    return
                self.default = self.hub.default
                self.targets = {
                    name: tip
                    for name, tip in self.hub.heads.items()
                    if name in self.hub.protected or self.protected_name(name)
                }
                for name, tip in self.targets.items():
                    local = "refs/remotes/" + self.remote.name + "/" + name
                    if (
                        git(repo.path, "rev-parse", "--verify", "--quiet", local, allowed=(0, 1))
                        != tip
                    ):
                        self.problem = "stale"
            else:
                ref = f"refs/remotes/{self.remote.name}/HEAD"
                value = git(repo.path, "symbolic-ref", "--quiet", ref, allowed=(0, 1))
                if value.startswith(ref[:-4]):
                    self.default = value[len(ref[:-4]) :]
                    self.remote_default = value
                    self.targets[self.default] = git(repo.path, "rev-parse", "--verify", ref)
        if not self.default:
            self.problem = "unknown_base"
        if git(repo.path, "rev-parse", "--is-shallow-repository") != "false":
            self.problem = "shallow"

    def upstream_source(self, name, upstream):
        # A configured fetch refspec can rename a server branch locally.
        tracking, remote, source = git(
            self.path,
            "for-each-ref",
            "--format=%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)",
            "refs/heads/" + name,
        ).split("\0")
        if tracking != upstream:
            raise InspectionError("upstream changed")
        if remote == ".":
            return None
        if remote != self.remote.name or not source.startswith("refs/heads/"):
            raise InspectionError("unknown upstream branch")
        return source.removeprefix("refs/heads/")

    def queried_upstream_source(self, name, upstream):
        source = self.upstream_source(name, upstream)
        if name not in self._upstream_sources or self._upstream_sources[name] != source:
            raise InspectionError("upstream lookup changed")
        return source

    def due(self, since, rule):
        return 0 < since <= self.now - self.cfg.days[rule] * 86400

    def protected_name(self, branch):
        return any(fnmatchcase(branch, pattern) for pattern in PROTECTED) or self.cfg.protected(
            "branch", branch, self.now
        )

    def protected(self, branch):
        return branch in self.targets or self.protected_name(branch)

    def classify(self, name):
        if self.protected(name):
            return keep("protected")
        if self.problem:
            return keep(self.problem)
        try:
            return self._decide(name)
        except (InspectionError, ValueError, OSError):
            return keep("incomplete")

    def _decide(self, name):
        tip, upstream = self.branches[name]
        pr = self.hub.pulls.get(name) if self.hub else None
        if pr and pr.state == "open":
            return keep("open")
        last, unused = latest(self.path, "refs/heads/" + name)
        if not 0 < last <= self.now:
            return keep("incomplete")
        if pr:
            # Completion evidence for the local name cannot clear another upstream.
            # Without a PR, the history policy checks the resolved upstream itself.
            if upstream and (
                upstream != f"refs/remotes/{self.remote.name}/{name}"
                or self.queried_upstream_source(name, upstream) != name
            ):
                return keep("mismatch")
            if not pr.matches(tip, self.hub.heads.get(name, tip), last, self.now):
                return keep("mismatch")
            if git(self.path, "rev-parse", "--verify", "refs/heads/" + name) != tip:
                return keep("mismatch")
            if pr.state == "closed":
                return auto("closed")
            # Squash and rebase can change commit IDs. Check the reported merge
            # result against the current eligible target, after matching the PR head.
            if pr.base not in self.targets or not ancestor(
                self.path, pr.merge, self.targets[pr.base]
            ):
                return keep("other_base")
            return auto("merged") if self.due(pr.when, "merged") else keep("grace")

        from .history_policy import classify_history

        return classify_history(self, name, tip, upstream, last, unused)

    def _target_reflog(self, name):
        ref = f"refs/heads/{name}"
        if self.hub:
            ref = f"refs/remotes/{self.remote.name}/{name}"
        elif self.remote_default and name == self.default:
            ref = self.remote_default
        if ref not in self._reflogs:
            log = git(self.path, "reflog", "show", "--date=unix", "--format=%H%x00%gD%x00%gs", ref)
            self._reflogs[ref] = [row.split("\0", 2) for row in log.splitlines()]
        return self._reflogs[ref]

    def integration(self, tip):
        return next((when for when in self.integrations(tip) if when is not None), None)

    def integrations(self, tip):
        """Yield each protected transition, or None for missing ref evidence."""
        for name, target in self.targets.items():
            if not ancestor(self.path, tip, target):
                continue
            entries = self._target_reflog(name)
            if not entries or entries[0][0] != target:
                yield None
                continue

            # A merge commit proves ancestry, not when this ref acquired it.
            # Walk back to the most recent transition from absent to present.
            descendants = git(self.path, "rev-list", "--ancestry-path", f"{tip}..{target}")
            contains = {tip, *descendants.splitlines()}
            oid, selector, message = entries[0]
            for previous in entries[1:]:
                if previous[0] not in contains:
                    break
                oid, selector, message = previous
            else:
                if not message.startswith("branch: Created from "):
                    if not message.startswith("commit (initial): "):
                        yield None  # Truncated history cannot establish the transition.
                    continue

            if target not in self._merges:
                history = git(self.path, "log", "--first-parent", "--merges", "--format=%P", target)
                self._merges[target] = {p for row in history.splitlines() for p in row.split()[1:]}
            # The walk above establishes that oid is tip or a descendant.
            # A fast-forward to either integrates tip at the ref transition.
            if fast_forward(message) or tip in self._merges[target]:
                when = int(selector.rsplit("@{", 1)[1].removesuffix("}"))
                if message.startswith("branch: Created from "):
                    # Creating a protected ref at an existing merge cannot
                    # start grace before either the ref or the commit existed.
                    when = max(when, int(git(self.path, "show", "-s", "--format=%ct", oid)))
                yield when
