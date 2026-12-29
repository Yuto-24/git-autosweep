"""Require one consistent PR for the same work before using its completion date."""

import re
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Pull:
    state: str
    tip: str
    base: str
    when: int
    merge: str = ""

    def matches(self, tip, remote_tip, last, now):
        # A branch may have been recreated or moved back to the same commit.
        # Reflogs have second precision, so ties cannot establish event order.
        return (
            self.state in ("closed", "merged")
            and self.tip == tip == remote_tip
            and 0 < last < self.when <= now
        )


OPEN = Pull("open", "", "", 0)
AMBIGUOUS = Pull("ambiguous", "", "", 0)


def count(connection):
    total = connection["totalCount"]
    if type(total) is not int or total < 0:
        raise ValueError("invalid count")
    return total


def timestamp(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError("expected a GitHub UTC timestamp in whole seconds")
    return int(datetime.fromisoformat(value).timestamp())


def oid(value):
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("invalid GitHub commit id")
    return value


def pull_for(fields, key, branch, slug):
    if count(fields["o" + key]):
        return OPEN  # Includes draft PRs, independently of past merges or closures.

    completed = fields["p" + key]
    nodes = completed["nodes"]
    if not isinstance(nodes, list):
        raise TypeError("invalid PR list")
    if not nodes:
        if count(completed):
            raise ValueError("missing PR")
        return None
    (pr,) = nodes
    if pr["headRefName"] != branch or pr["isCrossRepository"] is not False:
        return AMBIGUOUS
    # first:1 is only sufficient if there is exactly one completed PR.
    if count(completed) != 1 or not pr["headRepository"]:
        return AMBIGUOUS
    if pr["headRepository"]["nameWithOwner"].casefold() != slug.casefold():
        return AMBIGUOUS
    if pr["isDraft"] is True:
        return OPEN
    if pr["isDraft"] is not False or not isinstance(pr["id"], str) or not pr["id"]:
        raise ValueError("incomplete PR metadata")

    tip, base = oid(pr["headRefOid"]), pr["baseRefName"]
    if not isinstance(base, str) or not base or base == branch:
        raise ValueError("invalid PR refs")
    # Also look for a replacement using this commit under a different name.
    (final,) = pr["commits"]["nodes"]
    commit = final["commit"]
    if commit["oid"] != tip:
        return AMBIGUOUS
    related = commit["associatedPullRequests"]
    total = count(related)
    if total:
        (other,) = related["nodes"]
        if other["state"] == "OPEN":
            return OPEN
        if total != 1 or other["id"] != pr["id"] or other["state"] != pr["state"]:
            return AMBIGUOUS
    elif related["nodes"] != []:
        raise ValueError("inconsistent associated PRs")

    closed = timestamp(pr["closedAt"])
    if pr["state"] == "CLOSED" and pr["merged"] is False:
        if pr["mergedAt"] is not None or pr["mergeCommit"] is not None:
            return AMBIGUOUS
        return Pull("closed", tip, base, closed)
    if pr["state"] != "MERGED" or pr["merged"] is not True:
        return AMBIGUOUS
    merged = timestamp(pr["mergedAt"])
    if merged != closed:
        return AMBIGUOUS
    return Pull("merged", tip, base, merged, oid(pr["mergeCommit"]["oid"]))
