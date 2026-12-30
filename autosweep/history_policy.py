"""Local history evidence for branches without an applicable pull request."""

from itertools import pairwise
from typing import NamedTuple

from .git import InspectionError, git
from .policy import Policy, ancestor, auto, fast_forward, keep, review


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
    # A rename adds a reflog entry without acquiring a new tip. Keep the
    # original entry and timestamp, including for a run of consecutive renames.
    changes = [
        newer
        for newer, older in pairwise(entries)
        if newer.oid != older.oid or not newer.message.startswith("Branch: renamed ")
    ]
    changes.append(entries[-1])
    return changes


def check_upstream(policy, name, upstream, decision):
    if not upstream or not policy.remote:
        return decision
    if policy.hub:
        # Fetch refspecs may map a remote branch to a differently named local ref.
        tracking, remote, source = git(
            policy.path,
            "for-each-ref",
            "--format=%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)",
            "refs/heads/" + name,
        ).split("\0")
        if tracking != upstream:
            raise InspectionError("upstream changed")
        if remote == ".":
            # This lookup does not establish the local upstream's own tracking chain.
            return keep("incomplete")
        if remote != policy.remote.name or not source.startswith("refs/heads/"):
            raise InspectionError("unknown upstream branch")
        branch = source.removeprefix("refs/heads/")
        pr = policy.hub.pulls.get(branch)
        if pr:
            # Known PR protection also outranks inactivity and a missing server head.
            return keep("open") if pr.state == "open" else keep("incomplete")
        if branch not in policy.hub.heads:
            return review("gone")
        # The PR check covers local branch names. A head in the inventory
        # alone cannot clear a differently named upstream for automation.
        if decision.action == "automatic" and branch not in policy.branches:
            return keep("incomplete")
        return decision
    if not upstream.startswith(f"refs/remotes/{policy.remote.name}/"):
        return decision
    # Without an online inventory only the configured tracking ref is observable.
    # Its absence warrants review, never an automatic decision.
    if not git(policy.path, "rev-parse", "--verify", "--quiet", upstream, allowed=(0, 1)):
        return review("gone")
    return decision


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
        entries = [row.split("\0", 1) for row in log.splitlines()]
        for index, (oid, message) in enumerate(entries):
            if not fast_forward(message) or not ancestor(policy.path, tip, oid):
                continue
            # The temporary branch must have gained tip in this transition.
            if index + 1 == len(entries) or not ancestor(policy.path, tip, entries[index + 1][0]):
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


def post_merge_work(policy, fork, entries):
    # A base update and a merge into a protected target can share an OID.
    # Check whether any target acquired that OID while this branch held it.
    intervals = [
        (older.when, newer.when) for newer, older in pairwise(entries) if older.oid == fork
    ]
    if not intervals:
        return False
    return any(
        when is None or any(start <= when <= end for start, end in intervals)
        for when in policy.integrations(fork)
    )


def integrated_tip(policy, tip, entries, unused):
    acquired = entries[0].when
    merged = min(
        (when for when in policy.integrations(tip) if when is not None and when >= acquired),
        default=None,
    )
    if unused and len(entries) == 1 and merged is None:
        return auto("unused") if policy.due(acquired, "unused") else keep("grace")
    if merged is None or merged > policy.now:
        return keep("unknown_date")
    return auto("merged") if policy.due(merged, "merged") else keep("grace")


def classify_history(policy: Policy, name, tip, upstream, last, unused):
    entries = branch_history(policy, name, tip, last)
    if policy.discard and policy.discard[0] == name:
        if policy.discard[1] != tip:
            return keep("incomplete")
        return check_upstream(policy, name, upstream, auto("discarded"))

    bases = sorted(set(policy.targets.values()))
    forks = git(policy.path, "merge-base", "--all", tip, *bases).splitlines()
    if len(forks) != 1:
        return keep("incomplete")
    fork = forks[0]
    if fork != tip and (
        temporary_merge(policy, name, tip) or post_merge_work(policy, fork, entries)
    ):
        return keep("unique")
    if fork == tip:
        decision = integrated_tip(policy, tip, entries, unused)
    elif fully_undone(policy.path, fork, tip, entries):
        decision = auto("undone") if policy.due(entries[0].when, "undone") else keep("grace")
    else:
        decision = review("inactive") if policy.due(last, "inactive") else keep("unique")
    return check_upstream(policy, name, upstream, decision)
