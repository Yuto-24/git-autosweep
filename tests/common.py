import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autosweep.git import Repository
from autosweep.policy import Policy
from autosweep.settings import Settings

DAY = 86400
START = 1700000000


def run(path, *args, when=START):
    date = f"@{when} +0000"
    env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return subprocess.check_output(["git", *args], cwd=path, env=env, text=True).strip()


def create(path, default="main"):
    path.mkdir(parents=True, exist_ok=True)
    run(path, "init", "-q", "-b", default)
    (path / "tracked").write_text("first")
    (path / ".gitignore").write_text(".env\ndist/\n")
    run(path, "add", ".")
    run(path, "commit", "-qm", "initial")
    return path


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "HOME": tmp.name,
            "XDG_CONFIG_HOME": tmp.name + "/config",
            "LANG": "C.UTF-8",
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "git@example.invalid",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "git@example.invalid",
        }
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.repo = create(self.home / "projects" / "demo")
        self.tip = self.git("rev-parse", "HEAD")

    def git(self, *args, **kwargs):
        return run(self.repo, *args, **kwargs)

    def new_work(self):
        self.git("switch", "-qc", "topic")
        (self.repo / "tracked").write_text("change")
        self.git("commit", "-qam", "work", when=START + DAY)
        tip = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        return tip

    def policy(self, age=100, cfg=None):
        return Policy(Repository.open(self.repo), cfg or Settings(), START + DAY * age)
