"""Combine branch decisions with checkout-specific protection."""

import errno
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .git import InspectionError, Repository, Worktree, git, worktrees
from .policy import Decision, Policy, auto, keep, latest, review
from .worktree import operating, outside_index, reachable, reserved_branches


@dataclass(frozen=True)
class Item:
    branch: str | None
    path: str | None
    tip: str
    action: str
    reason: str
    files: tuple[str, ...] = ()


def argument_paths(proc: Path, cwd: Path):
    # Idle preview servers may hold no files open. Only resolve path-like
    # arguments, never include command lines in the report.
    options = {"--directory", "--root", "--cwd", "--dir", "-d"}
    previous = ""
    for arg in (proc / "cmdline").read_bytes().split(b"\0"):
        value = os.fsdecode(arg)
        flag = ""
        if value.startswith("-") and "=" in value:
            flag, value = value.split("=", 1)
        if value and (
            value.startswith(("/", "./", "../")) or flag in options or previous in options
        ):
            try:
                yield (cwd / value).resolve(strict=True)
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError as exc:
                if exc.errno != errno.ENAMETOOLONG:
                    raise
            except RuntimeError as exc:
                raise OSError("unresolvable process path") from exc
        previous = value


def busy_paths() -> set[Path]:
    """Collect visible process paths for this user."""
    paths = {Path.cwd()}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            state = (proc / "stat").read_text(errors="replace").rpartition(")")[2].split()
            if not state or len(state[0]) != 1:
                raise OSError("invalid process state")
            if state[0] == "Z":
                continue
            cwd = Path(os.readlink(proc / "cwd"))
            paths.add(cwd)
            for link in [proc / "exe", *(proc / "fd").iterdir()]:
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue  # A file descriptor closed during inspection.
                if target.startswith("/"):
                    paths.add(Path(target))
            # Resolve command-line paths only after sampling live kernel links.
            paths.update(argument_paths(proc, cwd))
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
        paths = git(path, "ls-files", "-z")
        attrs = git(path, "check-attr", "-z", "--stdin", "filter", data=os.fsencode(paths))
        values = attrs.rstrip("\0").split("\0")[2::3]
        if len(values) != paths.count("\0") or any(
            v not in ("unspecified", "unset") for v in values
        ):
            return keep("filter"), ()
    tracked = git(path, "ls-files", "--stage", "-v", "-z")
    entries = tracked.rstrip("\0").split("\0") if tracked else []
    names = set()
    for entry in entries:
        meta, name = entry.split("\t", 1)
        if not meta.startswith("H ") or meta.startswith("H 160000 "):
            return keep("index"), ()
        names.add(name)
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
    others = outside_index(path, names)
    if others:
        return review("files"), others
    return None, ()


def checkout(
    policy: Policy, tree: Worktree, decision: Decision, busy: set[Path] | None, retained: set[str]
):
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
    layout = git(
        path,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
        "--absolute-git-dir",
    )
    top, common, git_dir = map(Path, layout.split("\n"))
    if top != path or common != policy.path / ".git" or git_dir.parent != common / "worktrees":
        return keep("incomplete"), ()
    backlink = os.fsdecode((git_dir / "gitdir").read_bytes()).removesuffix("\n")
    if (git_dir / backlink).resolve(strict=True) != path / ".git":
        return keep("incomplete"), ()
    if operating(git_dir):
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
        if policy.due(last, "detached") and reachable(tree, retained, set(policy.targets.values())):
            return auto("detached"), ()
        return keep("detached_keep"), ()
    changed, _ = latest(path, "refs/heads/" + tree.branch)
    if policy.due(max(changed, last), "inactive"):
        return auto("tree_only"), ()
    return keep("working_copy"), ()


def items(repo: Repository, policy: Policy, busy: set[Path] | None):
    decisions = {name: policy.classify(name) for name in policy.branches}
    # Forced duplicate checkouts cannot qualify for combined removal independently.
    for name, count in Counter(tree.branch for tree in repo.trees if tree.branch).items():
        if count > 1 and name in decisions:
            decisions[name] = keep("linked")
    problem = policy.problem
    try:
        for name in reserved_branches(repo):
            if name in decisions:
                decisions[name] = keep("operation")
    except (OSError, InspectionError, ValueError):
        problem = "incomplete"
        decisions = dict.fromkeys(decisions, keep(problem))

    # Resolve linked branches first so detached checkouts can rely on the final
    # keep decisions regardless of Git's worktree ordering.
    results = {}
    retained = {"refs/heads/" + name for name, d in decisions.items() if d.action == "keep"}
    for tree in sorted(repo.trees, key=lambda tree: tree.branch is None):
        initial = decisions.get(tree.branch, keep(problem or "unique"))
        if tree.branch and (
            tree.branch not in decisions or tree.tip != policy.branches[tree.branch][0]
        ):
            initial = keep("incomplete")
        try:
            choice, files = checkout(policy, tree, initial, busy, retained)
        except (InspectionError, OSError, ValueError, RuntimeError):
            choice, files = keep("incomplete"), ()
        results[tree] = Item(
            tree.branch, str(tree.path), tree.tip, choice.action, choice.reason, files
        )
        if tree.branch in decisions and (
            choice.action != "automatic" or choice.reason == "tree_only"
        ):
            decisions[tree.branch] = keep("linked")
            retained.add("refs/heads/" + tree.branch)

    # A switch to another branch at the same commit is invisible to status.
    # Re-read all registrations before publishing either side of a decision.
    try:
        stable = worktrees(repo.path) == repo.trees
    except (InspectionError, OSError, ValueError):
        stable = False
    if not stable:
        decisions = dict.fromkeys(decisions, keep("incomplete"))
    for tree in repo.trees:
        if stable:
            yield results[tree]
        else:
            yield Item(tree.branch, str(tree.path), tree.tip, "keep", "incomplete")
    for name, outcome in decisions.items():
        yield Item(name, None, policy.branches[name][0], outcome.action, outcome.reason)
