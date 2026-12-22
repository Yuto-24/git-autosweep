"""Optional, read-only GitHub evidence via an authenticated gh installation."""

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime

from .git import InspectionError, Remote


@dataclass(frozen=True)
class Pull:
    state: str
    tip: str
    base: str
    when: int
    merge: str = ""


@dataclass
class GitHub:
    default: str
    heads: dict[str, str]
    protected: set[str]
    pulls: dict[str, Pull]


def api(*args):
    try:
        data = subprocess.run(
            ["gh", "api", "--hostname", "github.com", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
        return json.loads(data.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        raise InspectionError("github unavailable") from error


def pull_for(fields, key, branch):
    opened = fields["o" + key]["totalCount"]
    if type(opened) is not int or opened < 0:
        raise ValueError("invalid count")
    if opened:
        return Pull("open", "", "", 0)
    nodes = fields["p" + key]["nodes"]
    if nodes == []:
        return None
    (pr,) = nodes
    if pr["headRefName"] != branch or pr["isCrossRepository"] is not False:
        return Pull("ambiguous", "", "", 0)
    if pr["state"] == "CLOSED":
        return Pull(
            "closed",
            pr["headRefOid"],
            pr["baseRefName"],
            int(datetime.fromisoformat(pr["closedAt"]).timestamp()),
        )
    if pr["state"] != "MERGED":
        raise ValueError("unexpected state")
    return Pull(
        "merged",
        pr["headRefOid"],
        pr["baseRefName"],
        int(datetime.fromisoformat(pr["mergedAt"]).timestamp()),
        pr["mergeCommit"]["oid"],
    )


def lookup(remote: Remote, branches: list[str]) -> GitHub:
    if (
        remote.host != "github.com"
        or not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", remote.slug)
        or remote.slug.split("/")[-1] in {".", ".."}
    ):
        raise InspectionError("unsupported remote")
    owner, name = remote.slug.split("/")
    try:
        pages = api(f"repos/{remote.slug}/branches?per_page=100", "--paginate", "--slurp")
        if not isinstance(pages, list) or not pages:
            raise ValueError("missing pages")
        heads, protected = {}, set()
        for page in pages:
            if not isinstance(page, list):
                raise ValueError("invalid page")
            for row in page:
                branch = row["name"]
                if type(row["protected"]) is not bool or branch in heads:
                    raise ValueError("inconsistent branches")
                heads[branch] = row["commit"]["sha"]
                if row["protected"]:
                    protected.add(branch)
        default, pulls = "", {}
        for offset in range(0, max(1, len(branches)), 25):
            group = branches[offset : offset + 25]
            query = [
                "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){",
                "defaultBranchRef{name target{oid}}",
            ]
            for i, branch in enumerate(group):
                head = json.dumps(branch)
                query.extend(
                    [
                        f"o{i}:pullRequests(headRefName:{head},states:OPEN,first:1){{totalCount}}",
                        f"p{i}:pullRequests(headRefName:{head},states:[CLOSED,MERGED],first:1,",
                        "orderBy:{field:CREATED_AT,direction:DESC}){nodes{state headRefName headRefOid",
                        "baseRefName isCrossRepository closedAt mergedAt mergeCommit{oid}}}",
                    ]
                )
            response = api(
                "graphql",
                "-f",
                "owner=" + owner,
                "-f",
                "name=" + name,
                "-f",
                "query=" + " ".join(query) + "}}",
            )
            if response.get("errors"):
                raise ValueError("partial response")
            fields = response["data"]["repository"]
            base = fields["defaultBranchRef"]
            if (default and default != base["name"]) or heads[base["name"]] != base["target"][
                "oid"
            ]:
                raise ValueError("default branch changed")
            default = base["name"]
            for i, branch in enumerate(group):
                pull = pull_for(fields, str(i), branch)
                if pull:
                    pulls[branch] = pull
        return GitHub(default, heads, protected | {default}, pulls)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError) as exc:
        raise InspectionError("incomplete github evidence") from exc
