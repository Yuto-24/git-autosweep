"""Portable policy and machine-local scope. Reject malformed protection rules."""

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

DAYS = {"merged": 7, "unused": 7, "undone": 30, "inactive": 90, "detached": 7}
PROTECTED = (
    "main",
    "master",
    "develop",
    "dev",
    "production",
    "prod",
    "staging",
    "trunk",
    "stable",
    "release",
    "release/*",
)
PORTABLE = ("branch", "owner", "remote")
PATHS = ("directory", "clone", "worktree")
MODES = ("auto", "approve", "directories", "explicit")
STORAGE = ("all", "system", "other")


def config_dir() -> Path:
    root = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(root) / "git-autosweep"


def canonical(path: str) -> str:
    if not path:
        raise ValueError("empty path")
    return str(Path(path).expanduser().resolve())


def read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"invalid configuration {path}")
    return data


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Rule:
    kind: str
    value: str
    until: int = 0

    def __post_init__(self):
        if self.kind not in PORTABLE + PATHS or not isinstance(self.value, str) or not self.value:
            raise ValueError("invalid protection rule")
        if self.kind in PATHS and not Path(self.value).is_absolute():
            raise ValueError("relative path in protection rule")
        if type(self.until) is not int or self.until < 0:
            raise ValueError("invalid expiration")

    def matches(self, kind: str, candidate: str, now: int) -> bool:
        if kind != self.kind or (self.until and now >= self.until):
            return False
        if kind == "directory":
            return Path(candidate).is_relative_to(self.value)
        if kind == "branch":
            return fnmatchcase(candidate, self.value)
        if kind in ("owner", "remote"):
            return self.value.casefold() == candidate.casefold()
        return self.value == candidate


@dataclass
class Settings:
    mode: str = "current"
    paths: list[str] = field(default_factory=list)
    approvals: dict[str, str] = field(default_factory=dict)
    storage: str = "all"
    include_local: bool = True
    days: dict[str, int] = field(default_factory=lambda: DAYS.copy())
    rules: list[Rule] = field(default_factory=list)

    def protected(self, kind: str, candidate: str, now: int) -> bool:
        return any(rule.matches(kind, candidate, now) for rule in self.rules)

    def validate(self):
        if self.mode not in (*MODES, "current") or self.storage not in STORAGE:
            raise ValueError("unknown scope")
        if not isinstance(self.paths, list) or not all(
            isinstance(p, str) and Path(p).is_absolute() for p in self.paths
        ):
            raise ValueError("invalid paths")
        if bool(self.paths) != (self.mode in ("explicit", "directories")):
            raise ValueError("directories and explicit modes require paths; other modes take none")
        if type(self.include_local) is not bool or not isinstance(self.approvals, dict):
            raise ValueError("invalid device settings")
        if not all(isinstance(v, str) for v in self.approvals.values()):
            raise ValueError("invalid approval")
        if (
            not isinstance(self.days, dict)
            or self.days.keys() != DAYS.keys()
            or not all(type(days) is int and days >= 0 for days in self.days.values())
        ):
            raise ValueError("invalid grace periods")

    @classmethod
    def load(cls):
        root = config_dir()
        device = read(root / "device.json")
        shared = read(root / "shared.json")
        if set(device) - {"mode", "paths", "storage", "include_local", "approvals", "rules"}:
            raise ValueError("unknown device setting")
        if set(shared) - {"days", "rules"}:
            raise ValueError("unknown shared setting")
        rules = []
        for data, kinds in ((device, PATHS), (shared, PORTABLE)):
            entries = data.pop("rules", [])
            if not isinstance(entries, list):
                raise ValueError("invalid rules")
            for entry in entries:
                rule = Rule(**entry)
                if rule.kind not in kinds:
                    raise ValueError("rule in wrong settings file")
                rules.append(rule)
        settings = cls(**device, **shared, rules=rules)
        settings.validate()
        return settings

    def write(self, shared: bool = False):
        self.validate()
        data = asdict(self)
        keys = ("days",) if shared else ("mode", "paths", "storage", "include_local", "approvals")
        values = {key: data[key] for key in keys}
        kinds = PORTABLE if shared else PATHS
        values["rules"] = [asdict(rule) for rule in self.rules if rule.kind in kinds]
        save(config_dir() / ("shared.json" if shared else "device.json"), values)
