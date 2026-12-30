"""Read-only evidence for linked checkout previews."""

import os
import re
import stat
from pathlib import Path

from .git import InspectionError, Repository, Worktree, git


def outside_index(root: Path, tracked: set[str]) -> tuple[str, ...]:
    """Walk names only. Git omits some paths (including nested .git files).

    Neither ignore rules nor a generated directory name prove reproducibility.
    Don't follow links, cross filesystems or silently skip unreadable directories.
    """
    root_info = root.lstat()
    device = root_info.st_dev
    others = []

    def same_directory(info, expected):
        return (
            stat.S_ISDIR(info.st_mode)
            and info.st_dev == expected.st_dev
            and info.st_ino == expected.st_ino
        )

    def scan(directory, relative, expected, parent_fd=None):
        # Open relative to the already-verified parent. A symlink substitution
        # at any depth cannot redirect the walk into a different directory.
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            if not same_directory(os.fstat(fd), expected):
                raise InspectionError("directory replaced during checkout inspection")
            with os.scandir(fd) as entries:
                for entry in entries:
                    if not relative.parts and entry.name == ".git":
                        continue
                    info = entry.stat(follow_symlinks=False)
                    path = relative / entry.name
                    if info.st_dev != device:
                        raise InspectionError("mounted data in checkout")
                    if stat.S_ISDIR(info.st_mode):
                        scan(entry.name, path, info, fd)
                    elif not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                        raise InspectionError("special file in checkout")
                    else:
                        name = str(path)
                        if name in tracked:
                            tracked.remove(name)
                        else:
                            others.append(name)
            # An opened descriptor still refers to the original directory if
            # it is renamed. Refuse a stale clean result after such a change.
            current = os.stat(directory, dir_fd=parent_fd, follow_symlinks=False)
            if not same_directory(current, expected):
                raise InspectionError("directory replaced during checkout inspection")
        finally:
            os.close(fd)

    scan(root, Path(), root_info)
    if tracked:
        raise InspectionError("missing tracked files")
    return tuple(sorted(others))


def present(path: Path) -> bool:
    # Path.exists can also return False for permission errors.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def operating(admin: Path) -> bool:
    markers = (
        "MERGE_HEAD",
        "REVERT_HEAD",
        "CHERRY_PICK_HEAD",
        "REBASE_HEAD",
        "BISECT_START",
        "BISECT_LOG",
        "rebase-apply",
        "rebase-merge",
        "sequencer",
        "HEAD.lock",
        "index.lock",
    )
    return any(present(admin / marker) for marker in markers)


def reserved_branches(repo: Repository) -> set[str]:
    """Rebase and bisect can reserve branches other than the current HEAD."""
    common = repo.path / ".git"
    reserved = _reservations(common)
    linked = common / "worktrees"
    if present(linked):
        for admin in linked.iterdir():
            if not stat.S_ISDIR(admin.lstat().st_mode):
                raise InspectionError("unexpected checkout registration")
            reserved.update(_reservations(admin))
    return reserved


def _marker_text(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise InspectionError("unreadable operation state")
    return os.fsdecode(path.read_bytes()).removesuffix("\n")


def _reservations(admin: Path) -> set[str]:
    reserved = set()
    for marker in ("rebase-apply", "rebase-merge"):
        directory = admin / marker
        if not present(directory):
            continue
        name = _marker_text(directory / "head-name")
        if name.startswith("refs/heads/") and "\n" not in name:
            reserved.add(name.removeprefix("refs/heads/"))
        elif name != "detached HEAD":
            raise InspectionError("invalid rebase reservation")
    bisect = admin / "BISECT_START"
    if present(bisect):
        name = _marker_text(bisect)
        if not name or "\n" in name:
            raise InspectionError("invalid bisect reservation")
        # Git writes a short name, which can itself begin with refs/heads/.
        reserved.add(name)
        reserved.add(name.removeprefix("refs/heads/"))
    updates = admin / "rebase-merge/update-refs"
    if present(updates):
        lines = _marker_text(updates).split("\n")
        if len(lines) % 3:
            raise InspectionError("truncated ref updates")
        for i in range(0, len(lines), 3):
            ref, before, after = lines[i : i + 3]
            if not ref.startswith("refs/heads/") or not all(
                re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (before, after)
            ):
                raise InspectionError("invalid ref update")
            reserved.add(ref.removeprefix("refs/heads/"))
    for name in reserved:
        git(admin, "check-ref-format", "refs/heads/" + name)
    return reserved


def reachable(tree: Worktree, retained: set[str], targets: set[str]) -> bool:
    """Require a surviving ref, never just a reflog or another cleanup candidate."""
    refs = git(
        tree.path,
        "for-each-ref",
        "--contains=" + tree.tip,
        "--format=%(refname)%00%(objectname)%00%(symref)",
        "refs/heads",
        "refs/tags",
        "refs/remotes",
    )
    for row in refs.split("\n") if refs else ():
        ref, oid, symbolic = row.split("\0")
        if symbolic:
            continue
        if ref.startswith("refs/tags/") or ref in retained:
            return True
        if ref.startswith("refs/remotes/") and oid in targets:
            return True
    return False
