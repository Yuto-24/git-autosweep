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


def protected_name(name):
    return any(fnmatchcase(name, pattern) for pattern in PROTECTED)


class Policy:
    def __init__(self, repo: Repository, cfg: Settings, now: int, online=False):
        self.cfg, self.now, self.path = cfg, now, repo.path
        self.branches = refs(repo.path, "refs/heads")
        self.targets = {
            name: tip for name, (tip, _) in self.branches.items() if protected_name(name)
        }
        self.default = next((n for n in ("main", "master", "trunk") if n in self.branches), None)
        self.hub = None
        self.remote = None
        self.problem = None
        self._merges = {}
        self._fast_forwards = {}
        if repo.remotes:
            if len(repo.remotes) != 1:
                self.problem = "multiple_remotes"
                return
            self.remote = repo.remotes[0]
            if self.remote.host == "github.com":
                if not online:
                    self.problem = "github_offline"
                    return
                try:
                    self.hub = github.lookup(self.remote, list(self.branches))
                except InspectionError:
                    self.problem = "github_error"
                    return
                self.default = self.hub.default
                self.targets = {
                    name: tip
                    for name, tip in self.hub.heads.items()
                    if name in self.hub.protected or protected_name(name)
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
                    self.targets[self.default] = git(repo.path, "rev-parse", "--verify", ref)
        if not self.default:
            self.problem = "unknown_base"
        if git(repo.path, "rev-parse", "--is-shallow-repository") != "false":
            self.problem = "shallow"

    def due(self, since, rule):
        return 0 < since <= self.now - self.cfg.days[rule] * 86400

    def protected(self, branch):
        return (
            protected_name(branch)
            or branch in self.targets
            or self.cfg.protected("branch", branch, self.now)
        )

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
        if pr and (pr.state == "ambiguous" or pr.tip != tip):
            return keep("mismatch")
        last, unused = latest(self.path, "refs/heads/" + name)
        if not 0 < last <= self.now:
            return keep("incomplete")
        if pr:
            if last > pr.when or not 0 < pr.when <= self.now:
                return keep("mismatch")
            if pr.state == "closed":
                return auto("closed")
            if pr.base not in self.targets or not ancestor(
                self.path, pr.merge, self.targets[pr.base]
            ):
                return keep("other_base")
            return auto("merged") if self.due(pr.when, "merged") else keep("grace")

        if (
            self.hub
            and upstream
            and upstream == f"refs/remotes/{self.remote.name}/{name}"
            and name not in self.hub.heads
        ):
            return review("gone")
        bases = list(self.targets.values())
        if any(ancestor(self.path, tip, target) for target in bases):
            if unused:
                return auto("unused") if self.due(last, "unused") else keep("grace")
            when = self.integration(tip)
            if when:
                return auto("merged") if self.due(max(when, last), "merged") else keep("grace")
            return keep("unknown_date")

        # A reverted branch is compared with its own fork point, not with
        # today's base tree, which may have changed independently.
        fork = git(self.path, "merge-base", self.targets[self.default], tip)
        if fork != tip and git(self.path, "rev-parse", tip + "^{tree}") == git(
            self.path, "rev-parse", fork + "^{tree}"
        ):
            return auto("undone") if self.due(last, "undone") else keep("grace")
        return review("inactive") if self.due(last, "inactive") else keep("unique")

    def integration(self, tip):
        # First-parent merges prove when a side parent entered the target.
        # For a fast-forward, only use a dated target reflog entry.
        for name, target in self.targets.items():
            if target not in self._merges:
                history = git(
                    self.path, "log", "--first-parent", "--merges", "--format=%ct %P", target
                )
                merged = {}
                for row in history.splitlines():
                    stamp, _, *parents = row.split()
                    for parent in parents:
                        merged.setdefault(parent, int(stamp))
                self._merges[target] = merged
            if tip in self._merges[target]:
                return self._merges[target][tip]
            ref = f"refs/remotes/{self.remote.name}/{name}" if self.hub else f"refs/heads/{name}"
            if ref not in self._fast_forwards:
                log = git(self.path, "reflog", "show", "--date=unix", "--format=%H %gD %gs", ref)
                self._fast_forwards[ref] = {}
                for line in log.splitlines():
                    oid, selector, message = line.split(" ", 2)
                    if message.startswith("merge ") and message.endswith(": Fast-forward"):
                        self._fast_forwards[ref].setdefault(
                            oid, int(selector.rsplit("@{", 1)[1][:-1])
                        )
            if tip in self._fast_forwards[ref] and ancestor(self.path, tip, target):
                return self._fast_forwards[ref][tip]
        return None
