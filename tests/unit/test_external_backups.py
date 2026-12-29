import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

from external_support import KEY, Bucket, FakeStore, on_target

from vpsmith.platform import backup_manager, project_copies
from vpsmith.platform.ansible import failure_message
from vpsmith.platform.backup import BackupError, BackupPlaces, BackupTools, manifest_of
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.checks import ModelError
from vpsmith.platform.external import ExternalError, ExternalStore, StorageAccess
from vpsmith.platform.external_backups import DRAFT
from vpsmith.platform.model import State
from vpsmith.platform.project_copies import read_copies
from vpsmith.platform.secrets import ensure_local_age_identity, merge_secret_values
from vpsmith.platform.state import save_state
from vpsmith.platform.storage_settings import LOCAL, BackupPlan, ExternalStorage, StorageSettings

FIRST = ExternalStorage("s1", "Backblaze B2", "one.example", "bucket-one")
SECOND = ExternalStorage("s2", "Hetzner", "two.example", "bucket-two")
OUTSIDE = BackupPlan(local=False, storages=("s1",), keep=2)
SETTINGS = StorageSettings((FIRST,), update=OUTSIDE, manual=OUTSIDE, keep_deleted_days=0)
BOTH = StorageSettings(
    (FIRST, SECOND), update=BackupPlan(False, ("s1", "s2"), 2), manual=BackupPlan(False, ("s1", "s2"), 2)
)
PATHS = ("/srv/demo/data",)


class ExternalBackupTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.buckets = {"one.example": Bucket(), "two.example": Bucket()}
        self.first, self.second = self.buckets.values()
        self.events, self.notes = [], []
        self.fails = lambda argv: False
        self.playbooks = []
        seconds = count()  # the backups of one test never have the same time

        def manifest(package, inputs, cause):
            return {**manifest_of(package, inputs, cause), "created_at": f"2026-01-01T00:00:{next(seconds):02}+00:00"}

        self.enterContext(mock.patch.object(backup_manager, "manifest_of", manifest))

    def package(self, version="1.0.0"):
        path = self.data_dir / "releases" / "demo" / version
        (path / "ansible").mkdir(parents=True, exist_ok=True)
        for name in ("apply", "validate", "remove", "stop", "start"):
            (path / "ansible" / f"{name}.yml").write_text("- name: stub\n")
        (path / "module.yaml").write_text(
            "schema: 1\nid: demo\nkind: app\nversion: " + version + "\ndisplay_name: Demo\ninputs: []\nsecrets: []\n"
            "persistent_paths: [/srv/demo/data]\ncore: core-test\nrequires: []\n"
        )
        from vpsmith.platform.manifest import load_package

        return replace(load_package(path), release_tag=f"vpsmith/demo/{version}", release_commit="a" * 40)

    def manager(self, settings=SETTINGS, key=KEY):
        def operate(context, package, operation, inputs):
            self.events.append(operation)
            return SimpleNamespace(status="success", operation_id="0" * 32)

        stores = {
            item.id: FakeStore(StorageAccess(item, "alpha", "id", key, "password"), self.buckets[item.endpoint])
            for item in settings.storages
        }
        tools = BackupTools(
            operation_runner=operate, output_callback=self.notes.append, places=BackupPlaces(settings, stores)
        )
        manager = BackupManager(self.data_dir, None, backups=self.data_dir / "backups", tools=tools)
        manager.external.on_target = on_target(self.buckets, self.events, lambda argv: self.fails(argv))
        manager._run_automation = lambda name, values: self.playbooks.append((name, values))
        return manager

    def commands(self):
        """The events in short: the operations of the package and the commands of the storage."""
        return [
            item if isinstance(item, str) else item[item.index("restic") + 1] if "restic" in item else item[0]
            for item in self.events
        ]

    def test_the_package_stops_only_for_the_last_changes(self):
        created = self.manager().create(self.package())
        self.assertEqual(
            self.commands(),
            ["cat", "ls", "unlock", "backup", "stop", "backup", "tag", "start", "validate", "forget", "prune"],
        )
        (entry,) = self.manager().snapshots()
        self.assertEqual((entry.name, entry.places, entry.size_bytes), (created.name, ("s1",), 1000))
        self.assertEqual((entry.info.cause, entry.info.persistent_paths), ("manual", PATHS))
        self.assertFalse(created.exists())
        self.assertEqual(self.playbooks, [])  # nothing came to this machine
        self.assertFalse(any(DRAFT in item["tags"] for item in self.first.snapshots))

    def test_a_storage_without_an_answer_leaves_the_package_running(self):
        for state, key in ((True, KEY), (False, "wrong")):
            with self.subTest(offline=state):
                self.first.offline, self.events[:] = state, []
                with self.assertRaisesRegex(BackupError, "demo still runs"):
                    self.manager(key=key).create(self.package())
                self.assertEqual(self.events, [])

    def test_a_missing_folder_never_gives_a_backup(self):
        self.fails = lambda argv: argv[0] == "ls"
        with self.assertRaisesRegex(BackupError, "demo still runs"):
            self.manager().create(self.package())
        self.assertEqual((self.commands(), self.first.snapshots), (["cat", "ls"], []))

    def test_a_backup_that_is_not_complete_never_counts(self):
        self.fails = lambda argv: "tag" in argv
        with self.assertRaisesRegex(BackupError, "No external storage has the complete backup"):
            self.manager().create(self.package())
        self.assertEqual(self.commands()[-1], "start")  # the package runs again
        manager = self.manager()
        manager.external.refresh("s1")
        self.assertEqual(manager.snapshots(), [])
        self.fails = lambda argv: False
        manager.create(self.package())  # the next backup removes the rest of the failed one
        self.assertEqual(len(self.first.snapshots), 1)

    def test_one_of_two_storages_is_enough_and_the_list_shows_the_missing_copy(self):
        self.second.offline = True
        self.manager(BOTH).create(self.package())
        self.second.offline = False
        self.manager(BOTH).create(self.package())
        self.assertEqual({entry.places for entry in self.manager(BOTH).snapshots()}, {("s1", "s2"), ("s1",)})
        self.assertTrue(any("Hetzner is not reachable" in note for note in self.notes))

    def test_each_cause_keeps_its_own_number(self):
        manager = self.manager()
        for cause in ("manual", "update", "manual", "manual", "manual"):
            manager.create(self.package(), cause=cause)
        self.assertEqual(sorted(entry.info.cause for entry in manager.snapshots()), ["manual", "manual", "update"])
        self.assertEqual(len(self.first.snapshots), 3)

    def test_a_storage_that_missed_a_backup_keeps_its_older_ones(self):
        one = replace(BOTH, manual=BackupPlan(False, ("s1", "s2"), 1))
        name = self.manager(one).create(self.package()).name
        # The second storage has the old backup, the intermediate copy and the new backup that it does not complete.
        self.fails = lambda argv: "tag" in argv and len(self.second.snapshots) == 3
        self.manager(one).create(self.package())
        places = {entry.name: entry.places for entry in self.manager(one).snapshots()}
        self.assertEqual(sorted(places.values()), [("s1",), ("s2",)])
        self.assertEqual(places[name], ("s2",))

    def test_the_list_comes_back_from_the_storage(self):
        manager = self.manager()
        created = manager.create(self.package())
        (self.data_dir / "external.json").write_text("damaged")
        self.assertEqual(manager.snapshots(), [])
        manager.external.refresh("s1")
        self.assertEqual([entry.name for entry in manager.snapshots()], [created.name])

    def test_a_deleted_backup_can_come_back_until_its_time_is_over(self):
        kept = replace(SETTINGS, keep_deleted_days=30)
        manager = self.manager(kept)
        name = manager.create(self.package()).name
        manager.delete_snapshot(name)
        self.assertEqual(manager.snapshots(), [])
        with self.assertRaises(BackupError):
            manager.snapshot(name)
        self.assertEqual([entry.name for entry, _until in manager.deleted_snapshots()], [name])
        manager.undelete_snapshot(name)
        self.assertEqual([entry.name for entry in manager.snapshots()], [name])
        manager.delete_snapshot(name)
        index = manager.external._read()
        index["deleted"][name] = "2020-01-01T00:00:00+00:00"
        manager.external._write(index)
        manager.create(self.package())
        self.assertEqual(len(self.first.snapshots), 1)  # the time is over, thus the next backup deletes it for good
        self.assertEqual(manager.deleted_snapshots(), [])

    def test_a_backup_can_be_here_and_outside(self):
        settings = replace(SETTINGS, manual=BackupPlan(True, ("s1",), 2))
        manager = self.local_archives(self.manager(settings))
        created = manager.create(self.package())
        self.assertEqual([entry.places for entry in manager.snapshots()], [(LOCAL, "s1")])
        self.assertTrue(created.is_file())
        outside = self.manager(replace(SETTINGS, replace_local=True))
        outside.create(self.package())  # the settings do not want backups here any more
        self.assertFalse(created.exists())
        self.assertEqual([entry.places for entry in outside.snapshots()], [("s1",), ("s1",)])

    def local_archives(self, manager):
        """Make the archives of the target without a target."""
        ensure_local_age_identity(self.data_dir)
        manager._run_automation = lambda name, values: subprocess.run(
            ["tar", "--zstd", "-cf", values["vpsmith_archive_local"], "--files-from", "/dev/null"], check=True
        )
        return manager

    def test_newer_external_backups_replace_the_ones_left_here(self):
        here = BackupPlan(True, (), 2)
        inside = self.local_archives(self.manager(replace(SETTINGS, manual=here)))
        old = [inside.create(self.package()) for _ in range(2)]
        outside = self.manager()
        outside.create(self.package())
        self.assertEqual(len(outside.snapshots()), 2)
        outside.create(self.package())
        self.assertFalse(any(artifact.exists() for artifact in old))

    def test_the_ones_left_here_stay_without_a_new_external_backup(self):
        """`replace_local` waits for a complete backup outside, and an app export is not one."""
        inside = self.local_archives(self.manager(replace(SETTINGS, manual=BackupPlan(True, (), 2))))
        package = self.exporting()
        old = inside.create(package)
        changed = replace(SETTINGS, update=BackupPlan(True, ("s1",), 2), replace_local=True)
        self.fails = lambda argv: "tag" in argv
        self.local_archives(self.manager(changed)).create(package, cause="update")
        self.fails = lambda argv: False
        self.manager(changed).create_module_backup(package)
        self.assertTrue(old.exists())
        self.local_archives(self.manager(changed)).create(package, cause="update")
        self.assertFalse(old.exists())

    def test_restore_uses_the_storage_and_removes_paths_that_the_backup_does_not_have(self):
        manager = self.manager()
        name = manager.create(self.package()).name
        plan = SimpleNamespace(
            info=SimpleNamespace(artifact=manager.internal_dir / name),
            package=SimpleNamespace(persistent_paths=PATHS),
            replace_paths=(*PATHS, "/srv/demo/new"),
        )
        self.events.clear()
        manager._bring_back(plan, manager._restore_source(plan, self.data_dir / "missing"))
        self.assertEqual(self.playbooks, [("delete_paths.yml", {"vpsmith_persistent_paths": ["/srv/demo/new"]})])
        self.assertEqual(self.commands(), ["cat", "cat", "restore"])
        restore = self.events[-1]
        self.assertEqual(restore[restore.index("--target") :], ["--target", "/", "--include", PATHS[0], "--delete"])

    def test_an_unreachable_storage_stops_a_restore_before_the_package_stops(self):
        manager = self.manager()
        name = manager.create(self.package()).name
        self.first.offline = True
        with self.assertRaisesRegex(BackupError, "is not reachable.*did not run"):
            manager._restore_source(
                SimpleNamespace(info=SimpleNamespace(artifact=manager.internal_dir / name)), self.data_dir / "missing"
            )

    def exporting(self):
        """The package with an app export."""
        package = self.package()
        (package.path / "ansible" / "backup.yml").write_text("- name: stub\n")
        with (package.path / "module.yaml").open("a") as manifest:
            manifest.write("backup_artifact_paths: [/srv/demo/export]\n")
        return replace(package, backup_artifact_paths=("/srv/demo/export",))

    def test_an_app_export_can_be_here_and_outside(self):
        manager = self.local_archives(self.manager(replace(SETTINGS, manual=BackupPlan(True, ("s1",), 2))))
        package = self.exporting()
        for _ in range(3):
            manager.create_module_backup(package)
        places = [export.places for export in manager.module_backups()["demo"]]
        self.assertEqual(sorted(places), [(LOCAL,), (LOCAL,), ("s1",), ("s1",)])

    def test_an_app_export_goes_where_the_manual_backups_go(self):
        package = self.exporting()
        manager = self.manager()
        name = manager.create_module_backup(package)
        (export,) = manager.module_backups()["demo"]
        self.assertEqual((export.name, export.places), (name, ("s1",)))
        self.assertEqual(manager.snapshots(), [])
        self.assertIsNotNone(manager.external_export("demo", name))
        self.assertIsNone(manager.external_export("other", name))
        manager.delete_module_backup("demo", name)
        self.assertEqual(manager.module_backups(), {})


class ExternalStoreTests(unittest.TestCase):
    def store(self, returncode=0, stdout="", stderr=""):
        self.calls = []

        def execute(argv, *, options, timeout):
            self.calls.append((argv, options.env))
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        return ExternalStore(StorageAccess(FIRST, "alpha", "key-id", "secret-key", "secret-password"), execute)

    def test_secrets_are_only_in_the_environment(self):
        store = self.store(stdout="[]")
        store.snapshots()
        store.project_files()
        for argv, env in self.calls:
            self.assertNotIn("secret-", " ".join(argv))
            self.assertIn("secret-key", env.values())

    def test_a_failure_names_its_cause_and_never_the_key(self):
        causes = {
            "Stat: Access Denied.": "refused the access.*daily limits",
            "Forbidden: Forbidden\n\tstatus code: 403": "refused the access",
            "NoSuchBucket: The specified bucket does not exist": "bucket-one does not exist",
            "dial tcp: lookup one.example: no such host": "is not reachable",
            "strange secret-key": r"reports an error: strange \[REDACTED\]",
        }
        for output, message in causes.items():
            with self.subTest(output=output), self.assertRaisesRegex(ExternalError, message):
                self.store(1, stderr=output).snapshots()

    def test_only_studio_copies_count_as_project_files_newest_first(self):
        old, new = (f"alpha/project/2026010{day}T000000Z-0123abcd.vpsmith.age" for day in (1, 2))
        store = self.store(stdout="\n".join((old, "alpha/project/other.txt", new, "x/y/project/z")))
        self.assertEqual(store.project_files(), {"alpha": [new, old]})

    def test_a_repository_of_a_different_project_is_refused(self):
        with self.assertRaisesRegex(ExternalError, "different project with the name alpha"):
            self.store(12).open_repository()

    def test_the_failure_message_of_a_playbook_is_the_last_one(self):
        output = 'fatal: [managed]: FAILED! => {"changed": false, "msg": "first"}\nx {"msg": "say \\"hi\\"\\nend"}\n'
        self.assertEqual(failure_message(output), 'say "hi"\nend')
        self.assertEqual(failure_message("PLAY RECAP"), "")


class StorageSettingsTests(unittest.TestCase):
    def test_settings_survive_the_state(self):
        state = State("alpha", storage=BOTH)
        self.assertEqual(State.from_dict(state.to_dict()), state)

    def test_invalid_settings_are_refused(self):
        for build in (
            lambda: BackupPlan(local=False),
            lambda: BackupPlan(keep=0),
            lambda: StorageSettings(project_file=("s1",)),
            lambda: replace(FIRST, bucket="a/../b"),
            lambda: replace(FIRST, endpoint="https://one.example"),
            lambda: StorageSettings((FIRST, replace(SECOND, id="s1"))),
        ):
            with self.assertRaises(ModelError):
                build()


class ProjectCopyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace, self.backups = self.root / "workspace", self.root / "backups"
        self.workspace.mkdir()
        self.backups.mkdir()
        self.sealed = self.root / "alpha.vpsmith.age"
        self.sealed.write_bytes(b"sealed")
        self.bucket = Bucket()
        ensure_local_age_identity(self.workspace)
        merge_secret_values(
            self.workspace, None, {"__vpsmith_storage_s1_key_id": "id", "__vpsmith_storage_s1_key": KEY}
        )
        save_state(self.workspace, State("alpha", storage=replace(SETTINGS, project_file=("s1",))))

    def copy(self):
        with mock.patch.object(project_copies, "ExternalStore", lambda access: FakeStore(access, self.bucket)):
            project_copies.copy_project_file(self.workspace, self.sealed, self.backups)

    def test_only_a_changed_project_makes_a_new_copy(self):
        self.copy()
        self.copy()
        self.assertEqual(list(self.bucket.files.values()), [b"sealed"])
        (self.workspace / "note").write_text("changed")
        self.copy()
        self.assertEqual(len(self.bucket.files), 2)

    def test_a_failure_keeps_the_time_of_the_last_copy_and_is_tried_again(self):
        self.copy()
        last = read_copies(self.backups)["s1"]["at"]
        self.bucket.offline = True
        (self.workspace / "note").write_text("changed")
        self.copy()
        self.assertEqual(read_copies(self.backups)["s1"]["at"], last)
        self.assertIn("is not reachable", read_copies(self.backups)["s1"]["error"])
        self.bucket.offline = False
        self.copy()
        self.assertNotIn("error", read_copies(self.backups)["s1"])
        self.assertEqual(len(self.bucket.files), 2)

    def test_without_a_storage_for_it_nothing_leaves_this_machine(self):
        save_state(self.workspace, State("alpha", storage=SETTINGS))
        self.copy()
        self.assertEqual((self.bucket.files, read_copies(self.backups)), ({}, {}))


if __name__ == "__main__":
    unittest.main()
