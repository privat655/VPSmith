import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "http"))

from support import fake_age_tools

from vpsmith.platform.backup import BackupError, BackupTools, SnapshotUnhealthy
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.secrets import ensure_local_age_identity
from vpsmith.platform.storage_settings import StorageSettings

MODULE = (
    "schema: 1\nid: demo-app\nkind: app\nversion: 1.0.0\ndisplay_name: Demo\n"
    "core: core-x\nrequires: []\ninputs: []\nsecrets: []\npersistent_paths: {paths}\n"
)

RETENTION = StorageSettings().manual.keep


def make_package(data_dir: Path, persistent_paths="[]"):
    package = data_dir / "releases" / "demo-app" / "1.0.0"
    (package / "ansible").mkdir(parents=True)
    (package / "module.yaml").write_text(MODULE.format(paths=persistent_paths), encoding="utf-8")
    for name in ("apply", "validate", "remove"):
        (package / "ansible" / f"{name}.yml").write_text("---\n- name: stub\n", encoding="utf-8")
    from vpsmith.platform.manifest import load_package

    return replace(
        load_package(package),
        release_tag="vpsmith/demo-app/1.0.0",
        release_commit="a" * 40,
    )


class SnapshotInfoTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.data_dir = Path(tmp) / "open" / "project"
        self.data_dir.mkdir(parents=True)
        self.backups = Path(tmp) / "backups" / "project"
        self._age = self.enterContext(fake_age_tools())
        import vpsmith.platform.tools as tools

        ensure_local_age_identity(self.data_dir, execute=tools.run)
        runner = lambda *args, **kwargs: SimpleNamespace(status="success", operation_id="0" * 32)
        self.manager = BackupManager(
            self.data_dir, None, backups=self.backups, tools=BackupTools(operation_runner=runner)
        )

    def test_snapshot_info_reads_manifest_metadata(self):
        package = make_package(self.data_dir)
        artifact = self.manager.create(package, cause="update")
        invoked = len(self._age._invoked)
        listing = self.manager.snapshot_listing(artifact)
        self.assertEqual(len(self._age._invoked), invoked)
        self.assertEqual(listing.package_id, "demo-app")
        self.assertTrue((self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")).is_file())
        info = self.manager.snapshot_info(artifact)
        self.assertEqual(info.package_id, "demo-app")
        self.assertEqual(info.package_version, "1.0.0")
        self.assertEqual(info.release_tag, "vpsmith/demo-app/1.0.0")
        self.assertEqual(info.persistent_paths, ())
        self.assertEqual(info.cause, "update")
        self.assertIn("T", info.created_at)
        self.assertGreater(info.size_bytes, 0)

    def test_create_reports_a_failed_restart_and_keeps_the_safety_point(self):
        package = make_package(self.data_dir, persistent_paths='["/srv/demo"]')
        (package.path / "ansible" / "stop.yml").write_text("---\n- name: stub\n", encoding="utf-8")

        def runner(context, pkg, operation, inputs=None):
            statuses = {"stop": "success", "start": "failed"}
            return SimpleNamespace(status=statuses.get(operation, "success"), operation_id="0" * 32)

        manager = BackupManager(self.data_dir, None, backups=self.backups, tools=BackupTools(operation_runner=runner))

        def stub_automation(name, values):
            subprocess.run(
                ["tar", "--zstd", "-cf", values["vpsmith_archive_local"], "--files-from", "/dev/null"],
                check=True,
                capture_output=True,
            )

        manager._run_automation = stub_automation
        with self.assertRaises(SnapshotUnhealthy) as caught:
            manager.create(package)
        self.assertIn("did not start again", str(caught.exception))
        archives = list((self.backups / "internal").iterdir())
        self.assertEqual(len(archives), 1)  # published, and no staged, hidden archive is left
        self.assertFalse(archives[0].name.startswith("."))
        self.assertEqual([entry.name for entry in manager.snapshots()], [archives[0].name])

    def test_a_safety_point_is_listed_once_its_archive_is_complete(self):
        package = make_package(self.data_dir)
        listed_during_validation = None

        def runner(context, pkg, operation, inputs=None):
            nonlocal listed_during_validation
            if operation == "validate":  # the package is checked after the archive is published
                listed_during_validation = [entry.name for entry in manager.snapshots()]
            return SimpleNamespace(status="success", operation_id="0" * 32)

        manager = BackupManager(self.data_dir, None, backups=self.backups, tools=BackupTools(operation_runner=runner))
        artifact = manager.create(package)

        self.assertEqual(listed_during_validation, [artifact.name])
        self.assertTrue((self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")).is_file())
        self.assertEqual([entry.name for entry in manager.snapshots()], [artifact.name])

    def test_listing_index_cannot_change_restore_manifest_truth(self):
        artifact = self.manager.create(make_package(self.data_dir))
        index = self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")
        index.write_text(index.read_text(encoding="utf-8").replace('"demo-app"', '"other-app"'), encoding="utf-8")

        self.assertEqual(self.manager.snapshot_listing(artifact).package_id, "other-app")
        self.assertEqual(self.manager.snapshot_info(artifact).package_id, "demo-app")

    def test_snapshot_info_rejects_garbage(self):
        junk = self.backups / "internal" / "junk.tar.age"
        junk.parent.mkdir(parents=True, exist_ok=True)
        junk.write_bytes(b"not a snapshot")
        with self.assertRaises(BackupError):
            self.manager.snapshot_info(junk)

    def test_snapshots_and_module_backups_list_newest_first(self):
        package = make_package(self.data_dir)
        first, second = self.manager.create(package), self.manager.create(package)
        # Within one second and with random file names, only the recorded time can order them.
        for artifact, created in ((first, "2026-01-02T00:00:00+00:00"), (second, "2026-01-01T00:00:00+00:00")):
            index = self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")
            index.write_text(json.dumps({**json.loads(index.read_text(encoding="utf-8")), "created_at": created}))
        self.assertEqual([entry.name for entry in self.manager.snapshots()], [first.name, second.name])
        directory = self.backups / "module" / "demo-app"
        directory.mkdir(parents=True)
        older, newer = directory / "demo-app-ffff.tar.zst.age", directory / "demo-app-0000.tar.zst.age"
        for artifact, moment in ((older, 1_000), (newer, 2_000)):
            artifact.write_bytes(b"artifact")
            os.utime(artifact, (moment, moment))
        self.assertEqual([item.name for item in self.manager.module_backups()["demo-app"]], [newer.name, older.name])

    def test_an_archive_newer_than_the_project_file_is_listed_after_decrypting_its_manifest_once(self):
        artifact = self.manager.create(make_package(self.data_dir))
        cached = self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")
        cached.unlink()  # as after importing a project file older than this safety point
        invoked = len(self._age._invoked)
        [entry] = self.manager.snapshots()
        self.assertEqual((entry.name, entry.info.package_id), (artifact.name, "demo-app"))
        self.assertGreater(len(self._age._invoked), invoked)
        self.assertTrue(cached.is_file())
        invoked = len(self._age._invoked)
        self.assertEqual([item.name for item in self.manager.snapshots()], [artifact.name])
        self.assertEqual(len(self._age._invoked), invoked)  # cached again: no further decryption

    def test_an_archive_this_project_cannot_decrypt_is_listed_without_metadata(self):
        readable = self.manager.create(make_package(self.data_dir))
        foreign = self.backups / "internal" / "demo-app-1.0.0-foreign.tar.age"
        foreign.write_bytes(b"encrypted to another project")
        entries = {entry.name: entry for entry in self.manager.snapshots()}
        self.assertEqual(entries[readable.name].info.package_id, "demo-app")
        self.assertIsNone(entries[foreign.name].info)
        self.assertEqual(entries[foreign.name].size_bytes, len(b"encrypted to another project"))
        self.assertEqual(list(entries), [readable.name, foreign.name])  # unreadable ones last
        self.assertFalse((self.data_dir / "snapshot-index" / (foreign.name + ".manifest.json")).exists())

    def test_cached_entries_of_deleted_archives_are_dropped(self):
        artifact = self.manager.create(make_package(self.data_dir))
        self.manager.mark_restored(artifact)
        artifact.unlink()
        self.assertEqual(self.manager.snapshots(), [])
        self.assertEqual(list((self.data_dir / "snapshot-index").iterdir()), [])

    def test_delete_snapshot_removes_archive_and_cached_entries(self):
        artifact = self.manager.create(make_package(self.data_dir))
        self.manager.mark_restored(artifact)
        self.manager.delete_snapshot(artifact.name)
        self.assertFalse(artifact.exists())
        self.assertEqual(list((self.data_dir / "snapshot-index").iterdir()), [])
        with self.assertRaises(BackupError):
            self.manager.delete_snapshot("../outside.tar.age")

    def rewrite(self, artifact, **changes):
        index = self.data_dir / "snapshot-index" / (artifact.name + ".manifest.json")
        index.write_text(json.dumps({**json.loads(index.read_text(encoding="utf-8")), **changes}))

    def test_a_new_safety_point_keeps_the_newest_five_of_its_package(self):
        package = make_package(self.data_dir)
        foreign = self.manager.create(package)
        self.rewrite(foreign, package_id="other-app", created_at="2026-01-01T00:00:00+00:00")  # never counts
        older = [self.manager.create(package) for _ in range(RETENTION)]
        for day, artifact in enumerate(older, start=2):
            self.rewrite(artifact, created_at=f"2026-01-0{day}T00:00:00+00:00")
        newest = self.manager.create(package)
        remaining = {entry.name for entry in self.manager.snapshots()}
        self.assertEqual(remaining, {newest.name, foreign.name, *(artifact.name for artifact in older[1:])})
        self.assertFalse(older[0].exists())

    def test_retention_keeps_the_safety_point_from_before_a_still_failing_update(self):
        package = make_package(self.data_dir)
        history = self.data_dir / "history" / "operations.jsonl"
        history.parent.mkdir()

        def applied(finished_at):
            entry = {"operation": "apply", "status": "success", "package_id": "demo-app", "finished_at": finished_at}
            with history.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")

        applied("2026-01-01T12:00:00.000001+00:00")
        manual = self.manager.create(package)
        self.rewrite(manual, created_at="2026-01-01T00:00:00+00:00")
        attempts = []  # each failing update attempt takes its own safety point first
        for day in range(2, RETENTION + 3):
            attempts.append(self.manager.create(package, cause="update"))
            self.rewrite(attempts[-1], created_at=f"2026-01-0{day}T00:00:00+00:00")
        names = {entry.name for entry in self.manager.snapshots()}
        self.assertEqual(names, {manual.name, *(artifact.name for artifact in attempts)})

        applied("2026-01-09T00:00:00+00:00")  # the update succeeds; the older safety points may go
        newest = self.manager.create(package, cause="update")
        remaining = {entry.name for entry in self.manager.snapshots()}
        kept = attempts[-(RETENTION - 1) :]
        self.assertEqual(remaining, {manual.name, newest.name, *(artifact.name for artifact in kept)})

    def test_a_package_without_stop_yml_is_saved_from_running_services_and_says_so(self):
        package = make_package(self.data_dir, persistent_paths='["/srv/demo"]')
        lines = []
        runner = lambda *args, **kwargs: SimpleNamespace(status="success", operation_id="0" * 32)  # noqa: E731
        tools = BackupTools(operation_runner=runner, output_callback=lines.append)
        manager = BackupManager(self.data_dir, None, backups=self.backups, tools=tools)
        manager._run_automation = lambda name, values: subprocess.run(
            ["tar", "--zstd", "-cf", values["vpsmith_archive_local"], "--files-from", "/dev/null"], check=True
        )
        manager.create(package)
        self.assertIn("demo-app has no stop.yml; the backup reads the data of running services", "".join(lines))

    def test_a_new_app_export_keeps_the_newest_five_of_its_package(self):
        directory = self.backups / "module" / "demo-app"
        directory.mkdir(parents=True)
        for moment in range(1, RETENTION + 1):
            artifact = directory / f"demo-app-{moment}.tar.zst.age"
            artifact.write_bytes(b"export")
            os.utime(artifact, (moment, moment))
        package = make_package(self.data_dir)
        with (package.path / "module.yaml").open("a", encoding="utf-8") as manifest:
            manifest.write("backup_artifact_paths: [/srv/demo/export.tar]\n")
        (package.path / "ansible" / "backup.yml").write_text("---\n- name: stub\n", encoding="utf-8")
        package = replace(package, backup_artifact_paths=("/srv/demo/export.tar",))
        self.manager._run_automation = lambda name, values: Path(values["vpsmith_archive_local"]).write_bytes(b"x")
        created = self.manager.create_module_backup(package)
        names = [item.name for item in self.manager.module_backups()["demo-app"]]
        self.assertEqual(names[0], created)
        self.assertEqual(len(names), RETENTION)
        self.assertNotIn("demo-app-1.tar.zst.age", names)
        self.manager.delete_module_backup("demo-app", created)
        self.assertNotIn(created, [item.name for item in self.manager.module_backups()["demo-app"]])
        with self.assertRaises(BackupError):
            self.manager.delete_module_backup("..", "demo-app")


if __name__ == "__main__":
    unittest.main()
