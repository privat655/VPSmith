import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "http"))

from support import fake_age_tools

from vpsmith.platform.containers import ContainerError, ContainerStore
from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository, local_status
from vpsmith.platform.history import HistoryEntry, mark_running, read_history

PASSWORD = "correct horse battery staple"


class ContainerStoreTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        self.enterContext(fake_age_tools())
        self.store = ContainerStore(self.data)

    def leftovers(self, workspace: Path) -> list[Path]:
        """What a killed snapshot, Ansible run or secrets write leaves in the workspace."""
        paths = [
            workspace / "vpsmith-snapshot-x" / "storage.tar.zst",
            workspace / "vpsmith-ansible-y" / ".ansible-vars-z.yml",
            workspace / "vpsmith-secrets-w.json",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("plaintext\n", encoding="utf-8")
        return paths

    def test_password_limit_counts_utf8_bytes(self):
        ContainerStore._validate_password("ä" * 512)
        with self.assertRaisesRegex(ContainerError, "1024 bytes"):
            ContainerStore._validate_password("ä" * 513)

    def test_a_changed_password_seals_the_project_and_only_it_opens_it_then(self):
        project = self.store.create("alpha", PASSWORD)
        old_export = self.data.parent / "old.vpsmith.age"
        with self.store.export_config_backup() as exported:
            old_export.write_bytes(exported.read())
        for current, new, message in (
            ("wrong password!!", "brand new password", "current project password is wrong"),
            (PASSWORD, "too short", "at least 12 characters"),
            (PASSWORD, PASSWORD, "same as the current one"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ContainerError, message):
                self.store.change_password(current, new)
        self.store.change_password(PASSWORD, "brand new password")
        self.assertEqual(self.store.current, project)
        self.store.close()
        with self.assertRaises(ContainerError):
            self.store.open("alpha", PASSWORD)
        self.store.open("alpha", "brand new password")
        self.store.close()
        # An older copy keeps the old password: it is the limit the settings page names.
        self.assertEqual(ContainerStore(self.data.parent / "other").import_config_backup(old_export, PASSWORD), "alpha")

    def test_a_failed_seal_keeps_the_old_password(self):
        self.store.create("alpha", PASSWORD)
        with mock.patch.object(self.store, "_pack", side_effect=ContainerError("disk full")):
            with self.assertRaisesRegex(ContainerError, "disk full"):
                self.store.change_password(PASSWORD, "brand new password")
        self.store.close()  # seals with the password that still opens the container
        self.store.open("alpha", PASSWORD)

    def test_sealing_export_and_recovery_never_keep_interrupted_scratch(self):
        project = self.store.create("alpha", PASSWORD)
        paths = self.leftovers(project.path)
        self.store.persist(project)
        self.assertFalse(any(path.exists() for path in paths))
        paths = self.leftovers(project.path)
        self.store.export_config_backup().close()
        self.assertFalse(any(path.exists() for path in paths))
        paths = self.leftovers(project.path)
        later = ContainerStore(self.data)  # a later Studio sees the workspace unsealed
        later.recover("alpha", PASSWORD)
        self.assertFalse(any(path.exists() for path in paths))

    def test_recovery_records_the_operation_that_studio_did_not_finish(self):
        project = self.store.create("alpha", PASSWORD)
        entry = HistoryEntry("a", "restore", "app-y", "1.0.0", "running", None, "logs/a.log")
        mark_running(project.path, entry)
        recovered = ContainerStore(self.data).recover("alpha", PASSWORD)  # a later Studio sees the workspace unsealed
        self.assertEqual(
            [(item["operation"], item["status"]) for item in read_history(recovered.path)],
            [("restore", "failed"), ("validate", "failed")],
        )

    def test_a_close_cut_short_never_leaves_a_partial_workspace_to_reseal(self):
        project = self.store.create("alpha", PASSWORD)
        repo = initialize_repository(project.path)
        (repo / "module.yaml").write_text("x\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "initial\n", push=False)

        rmtree = shutil.rmtree

        def killed(path, *args, **kwargs):  # the process dies after deleting part of the workspace
            if Path(path) != project.path and not Path(path).name.startswith("vpsmith-deleted-"):
                return rmtree(path, *args, **kwargs)
            rmtree(Path(path) / "repo")
            raise SystemExit("killed during close")

        with mock.patch("vpsmith.platform.containers.shutil.rmtree", side_effect=killed), self.assertRaises(SystemExit):
            self.store.close()

        later = ContainerStore(self.data)  # the next Studio start
        self.assertEqual(later.unsealed, ())
        self.assertEqual(list(self.data.glob("vpsmith-*")), [])
        reopened = later.open("alpha", PASSWORD)
        self.assertTrue((reopened.path / "repo" / "module.yaml").is_file())

    def test_sealing_is_not_disturbed_by_concurrent_repository_status(self):
        project = self.store.create("alpha", PASSWORD)
        repo = initialize_repository(project.path)
        for index in range(100):
            (repo / "packages" / f"p{index}").mkdir(parents=True)
            (repo / "packages" / f"p{index}" / "module.yaml").write_text("x\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "initial\n", push=False)
        stop = threading.Event()

        def render_pages():  # what an unlocked page render did: read-only Git status
            while not stop.is_set():
                local_status(GitRepo(repo, None), remote=False)

        reader = threading.Thread(target=render_pages)
        reader.start()
        try:
            for _ in range(15):
                self.store.persist(project)
        finally:
            stop.set()
            reader.join()

    def export(self, name: str) -> Path:
        """A project file of the open project, closed afterwards."""
        artifact = self.data.parent / f"{name}-export.vpsmith.age"
        with self.store.export_config_backup() as exported:
            artifact.write_bytes(exported.read())
        self.store.close()
        return artifact

    def test_import_replaces_an_existing_project_only_when_asked_and_keeps_the_replaced_file(self):
        self.store.create("alpha", PASSWORD)
        older = self.export("alpha")
        project = self.store.open("alpha", PASSWORD)
        (project.path / "newer.txt").write_text("after the export\n", encoding="utf-8")
        self.store.close()
        current = (self.data / "projects" / "alpha.vpsmith.age").read_bytes()
        with self.assertRaisesRegex(ContainerError, "already exists"):
            self.store.import_config_backup(older, PASSWORD)
        self.assertEqual(self.store.import_config_backup(older, PASSWORD, replace=True), "alpha")
        [kept] = (self.data / "replaced").iterdir()
        self.assertRegex(kept.name, r"^alpha-\d{8}T\d{6}Z\.vpsmith\.age$")
        self.assertEqual(kept.read_bytes(), current)
        self.assertEqual((self.data / "replaced").stat().st_mode & 0o777, 0o700)
        reopened = self.store.open("alpha", PASSWORD)
        self.assertFalse((reopened.path / "newer.txt").exists())

    def test_import_keeps_the_safety_points_of_a_lost_station(self):
        self.store.create("alpha", PASSWORD)
        artifact = self.export("alpha")
        (self.data / "projects" / "alpha.vpsmith.age").unlink()  # a new station with the copied backups/
        snapshot = self.data / "backups" / "alpha" / "internal" / "core-1.0.0-x.tar.age"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b"safety point")
        self.assertEqual(self.store.import_config_backup(artifact, PASSWORD), "alpha")
        self.assertEqual(snapshot.read_bytes(), b"safety point")

    def test_startup_removes_unpublished_archives_and_keeps_safety_points(self):
        project = self.store.create("alpha", PASSWORD)
        self.assertEqual((self.data / "backups").stat().st_mode & 0o777, 0o700)
        internal, module = project.backups / "internal", project.backups / "module" / "app"
        for directory in (internal, module):
            directory.mkdir(parents=True)
        published = internal / "core-1.0.0-a.tar.age"
        exported = module / "app-b.tar.zst.age"
        staged = (internal / ".core-1.0.0-c.tar.age.new", module / ".app-d.tar.zst.age.new")
        for path in (published, exported, *staged):
            path.write_bytes(b"archive")
        self.store.close()
        ContainerStore(self.data)  # the next Studio start
        self.assertTrue(published.is_file() and exported.is_file())
        self.assertFalse(any(path.exists() for path in staged))


if __name__ == "__main__":
    unittest.main()
