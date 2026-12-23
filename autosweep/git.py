"""Git plumbing for a read-only preview."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


class InspectionError(Exception):
    """Repository state could not be verified."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str | None
    tip: str
    primary: bool
    locked: bool
    missing: bool


@dataclass(frozen=True)
class Remote:
    name: str
    host: str
    slug: str

    @classmethod
    def parse(cls, name: str, url: str):
        # Normalize SSH and HTTP spellings. Never expose credentials in reports.
        if "://" not in url and re.match(r"^(?:[^@/]+@)?[^/:]+:", url):
            url = "ssh://" + url.replace(":", "/", 1)
        parts = urlsplit(url)
        return cls(
            name,
            (parts.hostname or "").lower(),
            parts.path.rstrip("/").removesuffix(".git").lstrip("/"),
        )


def git(root: Path, *args: str, allowed=(0,), data: bytes = b"") -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") or k == "GIT_CONFIG_NOSYSTEM"
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_ALLOW_PROTOCOL="",
        LC_ALL="C",
    )
    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "maintenance.auto=false",
                "-c",
                "core.untrackedCache=false",
                *args,
            ],
            cwd=root,
            env=env,
            input=data,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InspectionError("git unavailable") from exc
    if proc.returncode not in allowed or proc.stderr.strip():
        raise InspectionError("git inspection failed")
    return os.fsdecode(proc.stdout).removesuffix("\n")


def worktrees(root: Path) -> list[Worktree]:
    records = git(root, "worktree", "list", "--porcelain", "-z")
    result = []
    for block in records.removesuffix("\0\0").split("\0\0"):
        fields = {}
        for line in block.split("\0"):
            key, _, value = line.partition(" ")
            fields[key] = value
        if "worktree" not in fields or "bare" in fields:
            raise InspectionError("expected a working repository")
        path = Path(fields["worktree"])
        if not path.is_absolute():
            raise InspectionError("invalid checkout path")
        result.append(
            Worktree(
                path,
                fields.get("branch", "").removeprefix("refs/heads/") or None,
                fields.get("HEAD", ""),
                not result,
                "locked" in fields,
                "prunable" in fields,
            )
        )
    return result


@dataclass
class Repository:
    path: Path
    identity: str
    remotes: list[Remote]
    trees: list[Worktree]

    @classmethod
    def open(cls, path: Path):
        path = path.resolve(strict=True)
        if not path.is_dir() or not (path / ".git").exists():
            raise InspectionError("not a checkout")
        trees = worktrees(path)
        main = trees[0].path.resolve(strict=True)
        if not any(tree.path == path for tree in trees):
            raise InspectionError("unregistered checkout")
        common = main / ".git"
        if not common.is_dir() or common.is_symlink():
            raise InspectionError("unsupported layout")
        if Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")) != common:
            raise InspectionError("unexpected repository")
        info = common.stat()
        remotes = []
        for name in git(main, "remote").splitlines():
            urls = git(main, "remote", "get-url", "--all", "--", name).splitlines()
            if not urls or not all(urls):
                raise InspectionError("unreadable remote")
            for url in urls:
                remotes.append(Remote.parse(name, url))
        return cls(main, f"{info.st_dev}:{info.st_ino}", remotes, trees)
