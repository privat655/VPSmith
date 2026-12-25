import subprocess
import tempfile
import unittest
from pathlib import Path

from vpsmith.platform.gitsync import GitRepo, changed_files, tag_dates
from vpsmith.platform.manifest import required_files, scan_packages
from vpsmith.platform.releases import ReleaseRef, adopt_repository_releases, materialize_release

MODULE = (
    "schema: 1\nid: {pid}\nkind: app\nversion: 1.0.0\ndisplay_name: {pid}\n"
    "core: core-x\nrequires: []\ninputs: []\nsecrets: []\npersistent_paths: []\n"
)


def write_package(root: Path, package_id: str = "demo-app", manifest: str | None = None):
    package = root / "packages" / package_id
    (package / "ansible").mkdir(parents=True)
    (package / "module.yaml").write_text(manifest or MODULE.format(pid=package_id), encoding="utf-8")
    for name in ("apply", "validate", "remove"):
        (package / "ansible" / f"{name}.yml").write_text("---\n- name: stub\n", encoding="utf-8")
    return package


class ScanPackagesTests(unittest.TestCase):
    def test_valid_and_invalid_are_reported_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_package(root, "good-app")
            broken = write_package(root, "bad-app", manifest="schema: 99\n")
            self.assertFalse((broken / "ansible" / "apply.yml").exists() is None)
            valid, invalid = scan_packages(root / "packages")
            self.assertEqual([package.id for package in valid], ["good-app"])
            self.assertEqual([item.package_id for item in invalid], ["bad-app"])
            self.assertIn("module.yaml stammt von einer neueren VPSmith-Version", invalid[0].error)

    def test_missing_root_is_empty(self):
        self.assertEqual(scan_packages(Path(tempfile.gettempdir()) / "does-not-exist-vpsmith"), ((), ()))

    def test_manifest_id_must_match_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_package(root, "directory-id", MODULE.format(pid="other-id"))
            valid, invalid = scan_packages(root / "packages")
            self.assertEqual(valid, ())
            self.assertIn("match its directory", invalid[0].error)


class RequiredFilesTests(unittest.TestCase):
    def test_kinds_and_unknown(self):
        self.assertIn("ansible/remove.yml", required_files("app"))
        self.assertIn("cloud-init.yaml.j2", required_files("core"))
        self.assertNotIn("ansible/remove.yml", required_files("core"))
        self.assertEqual(
            set(required_files(None)),
            {"module.yaml", "ansible/apply.yml", "ansible/validate.yml", "ansible/remove.yml", "cloud-init.yaml.j2"},
        )
        self.assertEqual(required_files("app")[0], "module.yaml")


class LocalGitHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self._git("init", "-b", "master")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "t")
        write_package(self.work)
        self._git("add", ".")
        self._git("commit", "-m", "init")
        self._git("tag", "vpsmith/demo-app/1.0.0")
        adopt_repository_releases(self.work, None)

    def _git(self, *args):
        subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True)

    def test_changed_files_reports_worktree_changes(self):
        self.assertEqual(changed_files(GitRepo(self.work, None), "packages/demo-app"), ())
        (self.work / "packages" / "demo-app" / "module.yaml").write_text("id: changed\n", encoding="utf-8")
        (self.work / "packages" / "demo-app" / "extra.yml").write_text("x\n", encoding="utf-8")
        changed = changed_files(GitRepo(self.work, None), "packages/demo-app")
        self.assertEqual(len(changed), 2)

    def test_tag_dates_maps_tags_to_timestamps(self):
        dates = tag_dates(GitRepo(self.work, None), "vpsmith/demo-app/*")
        self.assertIn("vpsmith/demo-app/1.0.0", dates)
        self.assertIn("T", dates["vpsmith/demo-app/1.0.0"])
        self.assertEqual(tag_dates(GitRepo(self.work, None), "vpsmith/other/*"), {})

    def test_observed_release_materializes_outside_authoritative_catalog(self):
        observed = materialize_release(
            self.tmp,
            GitRepo(self.work, None),
            ReleaseRef("demo-app", "1.0.0", "vpsmith/demo-app/1.0.0"),
            authority="observation",
        )

        self.assertEqual(observed.path, self.tmp / "release-observations/demo-app/1.0.0")
        self.assertFalse((self.tmp / "releases").exists())


if __name__ == "__main__":
    unittest.main()
