import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from autosweep.cli import main
from autosweep.discovery import Storage, discover
from autosweep.settings import Settings, config_dir

from .common import Sandbox, create


class TestDiscovery(Sandbox):
    def setUp(self):
        super().setUp()
        self.storage = Storage({Path("/")}, {Path("/")})

    def test_device_mounts(self):
        disks = [
            {
                "maj:min": str(i),
                "rm": False,
                "hotplug": False,
                "type": "disk",
                "tran": "usb" if i == 3 else None,
            }
            for i in range(1, 5)
        ]
        mounts = [
            {"target": target, "maj:min": str(i), "fstype": fs, "fsroot": "/"}
            for target, i, fs in [
                ("/mnt/wslg/distro", 1, "ext4"),
                ("/", 1, "ext4"),
                ("/data", 2, "ext4"),
                ("/usb", 3, "ext4"),
                ("/mnt/c", 4, "9p"),
                ("/net", 5, "nfs"),
            ]
        ]
        storage = Storage.classify(mounts, disks)
        self.assertEqual(storage.roots("all"), [Path("/"), Path("/data")])
        self.assertEqual(storage.roots("system"), [Path("/")])
        self.assertEqual(storage.roots("other"), [Path("/data")])
        self.assertFalse(storage.contains(Path("/net/repo")))

    def test_roots_outside_worktree_and_separate_clones(self):
        other = self.home / "other tree"
        self.git("worktree", "add", "-qb", "feature", str(other))
        twin = create(self.repo.parent / "sub" / "other")
        for d in (twin, self.repo):
            from .common import run

            run(d, "remote", "add", "origin", "git@github.com:team/demo.git")
        (self.repo.parent / "loop").symlink_to(self.repo.parent)
        self.assertEqual(0, main(["setup", "directories", str(self.repo.parent)]))
        results = list(discover(Settings.load(), 1, self.storage))
        self.assertCountEqual([f.path for f in results], [self.repo, twin])
        primary = next(f for f in results if f.path == self.repo)
        self.assertIn(other, [t.path for t in primary.repo.trees])
        self.assertEqual(0, main(["setup", "explicit", str(other), str(self.repo)]))
        self.assertEqual([self.repo], [f.path for f in discover(Settings.load(), 1)])

    def test_new_repository_requires_approval(self):
        with (
            patch.object(Storage, "detect", return_value=self.storage),
            patch.object(Storage, "roots", return_value=[self.repo.parent]),
        ):
            main(["setup", "approve"])
            self.assertEqual("pending", next(discover(Settings.load(), 1)).state)
            main(["approve", str(self.repo)])
            self.assertEqual("managed", next(discover(Settings.load(), 1)).state)
            self.repo.rename(self.home / "original")
            create(self.repo)
            self.assertEqual("pending", next(discover(Settings.load(), 1)).state)
            main(["setup", "auto"])
            self.assertEqual("managed", next(discover(Settings.load(), 1)).state)
            create(self.repo.parent / "later")
            self.assertEqual(len(list(discover(Settings.load(), 1))), 2)

    def test_exclusion_and_missing_paths(self):
        missing = self.home / "gone"
        main(["setup", "explicit", str(missing), str(self.repo), "--exclude-local"])
        states = [f.state for f in discover(Settings.load(), 1)]
        self.assertEqual(states, ["unavailable", "excluded"])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(1, main(["preview", "--json"]))
        self.assertEqual(
            [json.loads(line)["status"] for line in out.getvalue().splitlines()], states
        )

    def test_exception_scope_and_export(self):
        self.git("remote", "add", "origin", "https://github.com/org/project.git")
        main(["setup", "explicit", str(self.repo)])
        for kind, value in (
            ("directory", self.repo.parent),
            ("clone", self.repo),
            ("remote", "github.com/org/project"),
            ("owner", "org"),
        ):
            main(["protect", kind, str(value)])
            self.assertEqual(next(discover(Settings.load(), 1)).state, "excluded")
            main(["unprotect", kind, str(value)])
            self.assertEqual(next(discover(Settings.load(), 1)).state, "managed")
        with patch("time.time", return_value=1000):
            main(["protect", "branch", "wip/*", "--days", "1"])
        main(["grace", "unused", "15"])
        cfg = Settings.load()
        self.assertTrue(cfg.protected("branch", "wip/one", 1000))
        self.assertFalse(cfg.protected("branch", "wip/one", 87400))
        shared = (config_dir() / "shared.json").read_text()
        self.assertNotIn(str(self.home), shared)
        self.assertEqual(15, json.loads(shared)["days"]["unused"])

    def test_invalid_settings_cannot_drop_protection(self):
        config_dir().mkdir(parents=True)
        (config_dir() / "shared.json").write_text('{"rules": {"invalid": true}}')
        with self.assertRaises(ValueError):
            Settings.load()

    def test_clone_rules_resolve_linked_checkout_only(self):
        linked = self.home / "review"
        self.git("worktree", "add", "-qb", "review", str(linked))
        main(["setup", "explicit", str(self.repo)])
        for kind in ("worktree", "directory"):
            main(["protect", kind, str(linked)])
            self.assertTrue(Settings.load().protected(kind, str(linked), 1))
            self.assertFalse(Settings.load().protected(kind, str(self.repo), 1))
        for source, other in ((linked, self.repo), (self.repo, linked)):
            self.assertEqual(main(["protect", "clone", str(source)]), 0)
            self.assertEqual(next(discover(Settings.load(), 1)).state, "excluded")
            self.assertEqual(main(["unprotect", "clone", str(other)]), 0)
            self.assertEqual(next(discover(Settings.load(), 1)).state, "managed")

    def test_local_btrfs_subvolumes_and_bind_mounts(self):
        disks = [
            {"maj:min": dev, "rm": False, "hotplug": False, "type": "disk", "tran": tran}
            for dev, tran in (("8:0", None), ("8:1", "usb"), ("8:2", None))
        ]
        mounts = [
            {"target": "/", "maj:min": "8:0", "fstype": "btrfs", "fsroot": "/@"},
            {"target": "/home", "maj:min": "8:0", "fstype": "btrfs", "fsroot": "/@home"},
            {"target": "/mnt/alias", "maj:min": "8:0", "fstype": "btrfs", "fsroot": "/@home"},
            {
                "target": "/mnt/bind",
                "maj:min": "8:0",
                "fstype": "btrfs",
                "fsroot": "/@home/project",
                "fs-options": "rw,subvol=/@home",
            },
            {"target": "/usb", "maj:min": "8:1", "fstype": "btrfs", "fsroot": "/@data"},
            {"target": "/bind", "maj:min": "8:2", "fstype": "ext4", "fsroot": "/project"},
        ]
        storage = Storage.classify(mounts, disks)
        self.assertEqual(storage.roots("all"), [Path("/"), Path("/home")])
        self.assertTrue(storage.contains(Path("/home/user/repo")))

    def test_unprotect_saved_clone_with_broken_head(self):
        self.assertEqual(main(["protect", "clone", str(self.repo)]), 0)
        head = self.repo / ".git" / "HEAD"
        head.rename(head.with_name("HEAD.broken"))
        self.assertEqual(main(["unprotect", "clone", str(self.repo)]), 0)
        self.assertFalse(Settings.load().protected("clone", str(self.repo), 1))

    def test_anonymous_btrfs_devices_in_both_discovery_modes(self):
        disks = [
            {
                "path": f"/dev/{disk}",
                "maj:min": number,
                "rm": False,
                "hotplug": False,
                "type": "disk",
                "tran": transport,
            }
            for disk, number, transport in (("vda", "252:0", None), ("vdb", "252:16", "usb"))
        ]
        home = self.repo.parent
        mounts = [
            {
                "target": str(path),
                "maj:min": number,
                "fstype": "btrfs",
                "fsroot": "/@home",
                "source": source,
                "fs-options": "rw,subvol=/@home",
            }
            for path, number, source in (
                (home, "0:41", "/dev/vda"),
                (self.home / "duplicate", "0:42", "/dev/vda"),
                (self.home / "external", "0:43", "/dev/vdb"),
                (self.home / "unknown", "0:44", "/dev/unknown"),
            )
        ]
        storage = Storage.classify(mounts, disks)
        self.assertEqual(storage.roots("all"), [home])
        for cfg in (Settings(mode="auto"), Settings(mode="directories", paths=[str(home)])):
            with self.subTest(mode=cfg.mode):
                found = list(discover(cfg, 1, storage))
                self.assertEqual([(f.path, f.state) for f in found], [(self.repo, "managed")])
