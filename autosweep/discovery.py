"""Enumerate checkout roots without traversing symlinks or other mounts."""

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .git import InspectionError, Repository, git
from .settings import Settings


@dataclass(frozen=True)
class Storage:
    mounts: set[Path]
    local: set[Path]

    @classmethod
    def detect(cls):
        def query(*command):
            return json.loads(
                subprocess.check_output(command, timeout=20, stderr=subprocess.DEVNULL)
            )

        filesystems = query(
            "findmnt",
            "-J",
            "-l",
            "--nofsroot",
            "-o",
            "TARGET,FSTYPE,MAJ:MIN,FSROOT,FS-OPTIONS,SOURCE",
        )["filesystems"]
        disks = query("lsblk", "-J", "-o", "NAME,PATH,MAJ:MIN,RM,TRAN,HOTPLUG,TYPE")["blockdevices"]
        return cls.classify(filesystems, disks)

    @classmethod
    def classify(cls, filesystems, disks):
        internal, reject = set(), set()
        sources = {}

        def visit(node, external=False):
            external = (
                external
                or node["rm"]
                or node["hotplug"]
                or node["tran"] in ("usb", "firewire", "iscsi")
                or node["type"] in ("loop", "rom")
            )
            (reject if external else internal).add(node["maj:min"])
            if node.get("path"):
                sources[os.path.realpath(node["path"])] = node["maj:min"]
            for child in node.get("children", []):
                visit(child, external)

        for disk in disks:
            visit(disk)
        mounts, local, devices = set(), set(), set()
        for fs in sorted(filesystems, key=lambda f: len(f["target"])):
            path = Path(fs["target"])
            mounts.add(path)
            if fs["fstype"] in ("9p", "drvfs", "nfs", "nfs4", "cifs", "smb3", "autofs"):
                continue
            device, root = fs["maj:min"], fs["fsroot"]
            # Btrfs can report an anonymous 0:N mount ID. Match its source
            # to the block device before checking exclusions or duplicates.
            if fs["fstype"] == "btrfs" and device.startswith("0:"):
                source = fs.get("source") or ""
                if source.startswith("/dev/"):
                    device = sources.get(os.path.realpath(source), device)
            # A Btrfs subvolume has its own root. A bind of a directory
            # inside it has a different FSROOT from the mounted subvolume.
            if path != Path("/"):
                if device not in internal or device in reject:
                    continue
                if root != "/":
                    if fs["fstype"] != "btrfs":
                        continue
                    options = (fs.get("fs-options") or "").split(",")
                    if any(o.startswith("subvol=") and o != f"subvol={root}" for o in options):
                        continue
            key = (device, root)
            if key not in devices:
                local.add(path)
                devices.add(key)
        return cls(mounts, local)

    def roots(self, category):
        return sorted(
            p for p in self.local if category == "all" or (category == "system") == (p == Path("/"))
        )

    def contains(self, path: Path):
        mount = next((p for p in (path, *path.parents) if p in self.mounts), None)
        return mount in self.local


@dataclass
class Found:
    path: Path
    state: str
    repo: Repository | None = None


def walk(root: Path, storage: Storage, settings: Settings, now: int):
    pending = [root]
    while pending:
        path = pending.pop()
        if settings.protected("directory", str(path), now):
            continue
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    child = Path(entry.path)
                    if entry.name == ".git":
                        if not entry.is_symlink():
                            yield path
                    elif child not in storage.mounts and entry.is_dir(follow_symlinks=False):
                        pending.append(child)
        except PermissionError:
            # Device-wide discovery only covers accessible directories.
            if path == root:
                yield Found(path, "unavailable")
        except OSError:
            yield Found(path, "unavailable")


def excluded(repo: Repository, cfg: Settings, now: int) -> bool:
    for kind in ("directory", "clone"):
        if cfg.protected(kind, str(repo.path), now):
            return True
    for remote in repo.remotes:
        if cfg.protected("owner", remote.slug.split("/")[0], now):
            return True
        if any(
            cfg.protected("remote", key, now)
            for key in (remote.slug, f"{remote.host}/{remote.slug}")
        ):
            return True
    return not repo.remotes and not cfg.include_local


def candidates(cfg: Settings, now: int, storage: Storage | None):
    if cfg.mode == "current":
        yield Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
    elif cfg.mode == "explicit":
        yield from map(Path, cfg.paths)
    else:
        storage = storage or Storage.detect()
        roots = (
            list(map(Path, cfg.paths)) if cfg.mode == "directories" else storage.roots(cfg.storage)
        )
        for root in roots:
            if not storage.contains(root) or root.is_symlink():
                yield Found(root, "unavailable")
                continue
            yield from walk(root, storage, cfg, now)


def discover(cfg: Settings, now: int, storage: Storage | None = None):
    seen = set()
    for found in candidates(cfg, now, storage):
        if isinstance(found, Found):
            yield found
            continue
        if found in seen:
            continue
        try:
            repo = Repository.open(found)
        except (OSError, InspectionError, ValueError, RuntimeError):
            yield Found(found, "unavailable")
            continue
        if repo.path in seen:
            continue
        seen.add(repo.path)
        if excluded(repo, cfg, now):
            yield Found(repo.path, "excluded")
        elif cfg.mode == "approve" and cfg.approvals.get(str(repo.path)) != repo.identity:
            yield Found(repo.path, "pending")
        else:
            yield Found(repo.path, "managed", repo)
