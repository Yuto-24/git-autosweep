"""Local history evidence for branches without an applicable pull request."""

from typing import NamedTuple

from .git import InspectionError, git
from .policy import Policy, auto, fast_forward, keep, review


class Entry(NamedTuple):
    oid: str
    when: int
    message: str


def branch_history(policy, name, tip, last):
    """Read the current incarnation, newest first. Never trust a stale reflog."""
    ref = "refs/heads/" + name
    log = git(policy.path, "reflog", "show", "--date=unix", "--format=%H%x00%gD%x00%gs", ref)
    entries = []
    previous = last
    for row in log.splitlines():
        oid, selector, message = row.split("\0", 2)
        when = int(selector.rsplit("@{", 1)[1].removesuffix("}"))
        if not 0 < when <= previous or (not entries and when != last):
            raise InspectionError("inconsistent branch activity")
        entries.append(Entry(oid, when, message))
        previous = when
    if (
        not entries
        or entries[0].oid != tip
        or git(policy.path, "rev-parse", "--verify", ref) != tip
    ):
        raise InspectionError("branch changed")
    return entries


def upstream_gone(policy, upstream):
    if not upstream or not policy.remote:
        return False
    prefix = f"refs/remotes/{policy.remote.name}/"
    if not upstream.startswith(prefix):
        return False
    if policy.hub:
        return upstream.removeprefix(prefix) not in policy.hub.heads
    # Without an online inventory only the configured tracking ref is observable.
    # Its absence warrants review, never an automatic decision.
    return not git(policy.path, "rev-parse", "--verify", "--quiet", upstream, allowed=(0, 1))


def temporary_merge(policy, name, tip):
    """Only inspect other local branches that actually contain this commit."""
    refs = git(policy.path, "for-each-ref", "--contains", tip, "--format=%(refname)", "refs/heads")
    for ref in refs.splitlines():
        other = ref.removeprefix("refs/heads/")
        if other == name or policy.protected(other):
            continue
        parents = git(policy.path, "log", "--merges", "--format=%P", ref)
        if any(tip in row.split()[1:] for row in parents.splitlines()):
            return True
        log = git(policy.path, "reflog", "show", "--format=%H%x00%gs", ref)
        if any(
            row.startswith(tip + "\0") and fast_forward(row.split("\0", 1)[1])
            for row in log.splitlines()
        ):
            return True
    return False


def fully_undone(path, fork, tip, entries):
    # Equal endpoints alone also describe empty commits and imported histories.
    # Require an actual intermediate change and a complete linear record from
    # creation on the protected line through the return to its original tree.
    original = git(path, "rev-parse", fork + "^{tree}")
    if git(path, "rev-parse", tip + "^{tree}") != original:
        return False
    if entries[-1].oid != fork or not entries[-1].message.startswith("branch: Created from "):
        raise InspectionError("unknown starting point")
    history = git(path, "log", "--format=%H %T %P", f"{fork}..{tip}")
    changed = False
    for row, current, prior in zip(history.splitlines(), entries[:-1], entries[1:], strict=True):
        commit, tree, *parents = row.split()
        if commit != current.oid or parents != [prior.oid]:
            raise InspectionError("cannot establish a linear undo")
        changed |= tree != original
    return changed


def classify_history(policy: Policy, name, tip, upstream, last, unused):
    entries = branch_history(policy, name, tip, last)
    if policy.discard and policy.discard[0] == name:
        return auto("discarded") if policy.discard[1] == tip else keep("incomplete")
    if upstream_gone(policy, upstream):
        return review("gone")

    bases = sorted(set(policy.targets.values()))
    forks = git(policy.path, "merge-base", "--all", tip, *bases).splitlines()
    if len(forks) != 1:
        return keep("incomplete")
    fork = forks[0]
    if fork == tip:
        if unused and len(entries) == 1:
            return auto("unused") if policy.due(last, "unused") else keep("grace")
        when = policy.integration(tip)
        if not when or not 0 < when <= policy.now:
            return keep("unknown_date")
        if entries[-1].when > when or (
            when < last and entries[0].message.startswith(("reset: ", "branch: Reset to "))
        ):
            return keep("unknown_date")
        return auto("merged") if policy.due(max(when, last), "merged") else keep("grace")

    if temporary_merge(policy, name, tip):
        return keep("unique")
    # A tip that was already integrated before further work on this branch
    # must not become the baseline for treating that work as discarded.
    if any(entry.oid == fork for entry in entries[1:-1]):
        return keep("unique")
    if fully_undone(policy.path, fork, tip, entries):
        return auto("undone") if policy.due(last, "undone") else keep("grace")
    return review("inactive") if policy.due(last, "inactive") else keep("unique")
