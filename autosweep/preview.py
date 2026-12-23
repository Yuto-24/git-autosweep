"""Combine branch decisions with checkout-specific protection."""

import os
from dataclasses import dataclass
from pathlib import Path

from .git import InspectionError, Repository, Worktree, git
from .policy import Decision, Policy, ancestor, auto, keep, latest, review


@dataclass(frozen=True)
class Item:
    branch: str | None
    path: str | None
    tip: str
    action: str
    reason: str
    files: tuple[str, ...] = ()


def busy_paths() -> set[Path]:
    """Collect visible working directories, executables and open files for this user."""
    paths = {Path.cwd()}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            if (proc / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[0] == "Z":
                continue
            for link in [proc / "cwd", proc / "exe", *(proc / "fd").iterdir()]:
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue  # A file descriptor closed during inspection.
                if target.startswith("/"):
                    paths.add(Path(target))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return paths


def inspect_files(path: Path, tip: str):
    # A configured clean filter (including system-wide LFS) may be unused.
    # Disable commands during status and keep files with assigned filters.
    filters = git(
        path,
        "config",
        "--null",
        "--name-only",
        "--get-regexp",
        r"^filter\..*\.(clean|process)$",
        allowed=(0, 1),
    )
    overrides = []
    for key in filters.rstrip("\0").split("\0") if filters else []:
        overrides.extend(["-c", key + "="])
    if filters:
        names = git(path, "ls-files", "-z")
        attrs = git(path, "check-attr", "-z", "--stdin", "filter", data=os.fsencode(names))
        values = attrs.rstrip("\0").split("\0")[2::3]
        if len(values) != names.count("\0") or any(
            v not in ("unspecified", "unset") for v in values
        ):
            return keep("filter"), ()
    tracked = git(path, "ls-files", "--stage", "-v", "-z")
    if tracked:
        entries = tracked.rstrip("\0").split("\0")
        if any(not entry.startswith("H ") or entry.startswith("H 160000 ") for entry in entries):
            return keep("index"), ()
    status = git(
        path,
        *overrides,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=no",
        "--ignore-submodules=none",
        "--no-renames",
    )
    if status or git(path, "rev-parse", "--verify", "HEAD") != tip:
        return keep("dirty"), ()
    # Omitting --exclude-standard intentionally includes ignored files.
    others = git(path, "ls-files", "--others", "-z")
    if others:
        return review("files"), tuple(others.rstrip("\0").split("\0"))
    return None, ()


def checkout(policy: Policy, tree: Worktree, decision: Decision, busy: set[Path] | None):
    path = tree.path
    if tree.primary:
        return keep("primary"), ()
    if tree.locked:
        return keep("locked"), ()
    if tree.missing or not path.is_dir():
        return keep("unavailable"), ()
    if any(policy.cfg.protected(kind, str(path), policy.now) for kind in ("worktree", "directory")):
        return keep("protected"), ()
    if decision.action == "keep" and decision.reason not in ("unique", "unknown_date"):
        return decision, ()
    if busy and any(p.is_relative_to(path) for p in busy):
        return keep("busy"), ()
    if path.resolve(strict=True) != path or (path / ".git").is_symlink():
        return keep("incomplete"), ()
    if Path(git(path, "rev-parse", "--show-toplevel")) != path:
        return keep("incomplete"), ()
    if (
        Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        != policy.path / ".git"
    ):
        return keep("incomplete"), ()
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
    markers = (
        "MERGE_HEAD",
        "REVERT_HEAD",
        "CHERRY_PICK_HEAD",
        "BISECT_START",
        "rebase-apply",
        "rebase-merge",
        "sequencer",
        "index.lock",
    )
    if any((git_dir / marker).exists() for marker in markers):
        return keep("operation"), ()
    local, files = inspect_files(path, tree.tip)
    if busy is None and (local is None or local.action != "keep"):
        return keep("usage_unknown"), files
    if local:
        return local, files
    if decision.action == "automatic":
        return decision, ()
    last, _ = latest(path, "HEAD")
    last = max(last, int(path.stat().st_mtime))
    if tree.branch is None:
        if policy.due(last, "detached") and any(
            ancestor(path, tree.tip, target) for target in policy.targets.values()
        ):
            return auto("detached"), ()
        return keep("detached_keep"), ()
    changed, _ = latest(path, "refs/heads/" + tree.branch)
    if policy.due(max(changed, last), "inactive"):
        return auto("tree_only"), ()
    return keep("working_copy"), ()


def items(repo: Repository, policy: Policy, busy: set[Path] | None):
    decisions = {name: policy.classify(name) for name in policy.branches}
    # A detached HEAD during a rebase can hide a reserved branch.
    # Do not advertise the former branch as eligible during that operation.
    for tree in repo.trees:
        if tree.branch is not None:
            continue
        try:
            if tree.missing:
                raise InspectionError("cannot verify detached checkout reservations")
            admin = Path(git(tree.path, "rev-parse", "--absolute-git-dir"))
            for marker in ("rebase-apply/head-name", "rebase-merge/head-name", "BISECT_START"):
                file = admin / marker
                if file.exists():
                    name = file.read_text().removesuffix("\n").removeprefix("refs/heads/")
                    if name in decisions:
                        decisions[name] = keep("operation")
        except (OSError, InspectionError, UnicodeError):
            decisions = dict.fromkeys(decisions, keep("incomplete"))

    for tree in repo.trees:
        initial = decisions.get(tree.branch, keep(policy.problem or "unique"))
        if tree.branch and (
            tree.branch not in decisions or tree.tip != policy.branches[tree.branch][0]
        ):
            initial = keep("incomplete")
        try:
            choice, files = checkout(policy, tree, initial, busy)
        except (InspectionError, OSError, ValueError, RuntimeError):
            choice, files = keep("incomplete"), ()
        yield Item(tree.branch, str(tree.path), tree.tip, choice.action, choice.reason, files)
        if tree.branch in decisions and (
            choice.action != "automatic" or choice.reason == "tree_only"
        ):
            decisions[tree.branch] = keep("linked")
    for name, outcome in decisions.items():
        yield Item(name, None, policy.branches[name][0], outcome.action, outcome.reason)
