"""Format versions: data of an older VPSmith version is upgraded step by step, newer data is refused."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "http"))

from support import fake_age_tools

from vpsmith.platform import migrations
from vpsmith.platform.backup import INTERNAL_SNAPSHOT_SCHEMA, BackupError
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.containers import ContainerError, ContainerStore
from vpsmith.platform.manifest import PACKAGE_SCHEMA, PackageError, _parse_manifest
from vpsmith.platform.migrations import FormatError, migrate_project, upgrade_document
from vpsmith.platform.secrets import ensure_local_age_identity, load_optional_secrets, merge_secret_values
from vpsmith.platform.state import load_state
from vpsmith.platform.storage_settings import StorageSettings

PASSWORD = "correct horse battery staple"


def set_schema(workspace: Path, schema) -> None:
    path = workspace / "state.json"
    state = json.loads(path.read_text())
    state["schema"] = schema
    path.write_text(json.dumps(state))


def raise_schema(workspace: Path) -> None:
    """A step as a format change would add it: it rewrites what changed and the version."""
    path = workspace / "state.json"
    state = json.loads(path.read_text())
    with (workspace / "steps").open("a") as steps:
        steps.write(f"{state['schema']}\n")
    state["schema"] += 1
    path.write_text(json.dumps(state))


class FormatVersionTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.workspace / "state.json").write_text(json.dumps({"schema": 4, "project_name": "alpha"}))

    def test_a_current_or_unreadable_project_is_left_to_the_state_validation(self):
        self.assertIsNone(migrate_project(self.workspace))
        set_schema(self.workspace, "4")
        self.assertIsNone(migrate_project(self.workspace))
        (self.workspace / "state.json").write_text("{")
        self.assertIsNone(migrate_project(self.workspace))

    def test_an_older_project_runs_every_step_in_order(self):
        set_schema(self.workspace, 1)
        with (
            mock.patch.object(migrations, "PROJECT_FORMAT", 3),
            mock.patch.dict(migrations.PROJECT_STEPS, {1: raise_schema, 2: raise_schema}),
        ):
            self.assertEqual(migrate_project(self.workspace), 1)
        self.assertEqual((self.workspace / "steps").read_text(), "1\n2\n")
        self.assertEqual(json.loads((self.workspace / "state.json").read_text())["schema"], 3)

    def test_a_newer_or_dropped_project_format_is_refused_unchanged(self):
        set_schema(self.workspace, 5)
        with self.assertRaisesRegex(FormatError, "newer VPSmith version.*format 5.*up to format 4"):
            migrate_project(self.workspace)
        set_schema(self.workspace, 1)
        with self.assertRaisesRegex(FormatError, "format 1, which this VPSmith version does not read any more"):
            migrate_project(self.workspace)
        self.assertEqual(json.loads((self.workspace / "state.json").read_text())["schema"], 1)

    def test_immutable_documents_are_upgraded_in_memory(self):
        steps = {1: lambda raw: {**raw, "schema": 2, "renamed": raw["old"]}}
        old = {"schema": 1, "old": "value"}
        self.assertEqual(upgrade_document(old, 2, steps, "Dokument"), {"schema": 2, "old": "value", "renamed": "value"})
        self.assertEqual(old, {"schema": 1, "old": "value"})
        current = {"schema": 2}
        self.assertIs(upgrade_document(current, 2, steps, "Dokument"), current)
        self.assertEqual(upgrade_document(["no", "object"], 2, steps, "Dokument"), ["no", "object"])
        with self.assertRaisesRegex(FormatError, "Dokument comes from a newer"):
            upgrade_document({"schema": 3}, 2, steps, "Dokument")

    def test_snapshots_and_packages_of_a_newer_version_name_the_reason(self):
        with self.assertRaisesRegex(BackupError, "backup comes from a newer"):
            BackupManager._validate_manifest_dict({"schema": INTERNAL_SNAPSHOT_SCHEMA + 1})
        with self.assertRaisesRegex(PackageError, "module.yaml comes from a newer"):
            _parse_manifest(self.workspace, {"schema": PACKAGE_SCHEMA + 1, "kind": "app"})


class ContainerMigrationTests(unittest.TestCase):
    """Opening, importing and resealing upgrade the project; a container is also the B2 format."""

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        self.enterContext(fake_age_tools())
        self.store = ContainerStore(self.data)
        project = self.store.create("alpha", PASSWORD)
        set_schema(project.path, 1)  # as an earlier VPSmith version sealed it
        self.store.close()
        self.enterContext(mock.patch.dict(migrations.PROJECT_STEPS, {1: raise_schema}))

    def test_opening_upgrades_in_scratch_and_reports_the_older_format(self):
        opened = self.store.open("alpha", PASSWORD)
        self.assertEqual(opened.migrated_from, 1)
        self.assertEqual(load_state(opened.path).schema, 4)
        self.store.close()  # sealed in the current format
        self.assertIsNone(self.store.open("alpha", PASSWORD).migrated_from)

    def test_a_newer_project_is_refused_and_leaves_no_workspace(self):
        project = self.store.open("alpha", PASSWORD)
        set_schema(project.path, 5)
        self.store.close()
        with self.assertRaisesRegex(ContainerError, "newer VPSmith version"):
            self.store.open("alpha", PASSWORD)
        self.assertEqual(list((self.data / "open").iterdir()), [])
        self.assertEqual(list(self.data.glob("vpsmith-*")), [])

    def test_import_accepts_an_older_b2_file_and_opening_upgrades_it(self):
        artifact = self.data.parent / "alpha-B2.vpsmith.age"
        shutil.copyfile(self.data / "projects" / "alpha.vpsmith.age", artifact)
        (self.data / "projects" / "alpha.vpsmith.age").unlink()
        shutil.rmtree(self.data / "backups" / "alpha")
        self.assertEqual(self.store.import_config_backup(artifact, PASSWORD), "alpha")
        self.assertEqual(self.store.open("alpha", PASSWORD).migrated_from, 1)

    def test_resealing_an_unsealed_older_workspace_upgrades_it(self):
        project = self.store.open("alpha", PASSWORD)
        set_schema(project.path, 1)
        later = ContainerStore(self.data)  # the Studio that ended without sealing is gone
        self.assertEqual(later.unsealed, ("alpha",))
        self.assertEqual(later.recover("alpha", PASSWORD).migrated_from, 1)

    def test_a_project_of_format_3_keeps_its_backups_on_this_machine(self):
        project = self.store.open("alpha", PASSWORD)
        state = json.loads((project.path / "state.json").read_text())
        del state["storage"]
        (project.path / "state.json").write_text(json.dumps({**state, "schema": 3}))
        self.store.close()
        opened = self.store.open("alpha", PASSWORD)
        self.assertEqual(opened.migrated_from, 3)
        self.assertEqual(load_state(opened.path).storage, StorageSettings())


class SecretOwnershipTests(unittest.TestCase):
    """Format 2 kept one value per secret id, so two packages with the same id shared it."""

    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(fake_age_tools())
        ensure_local_age_identity(self.workspace)
        (self.workspace / "state.json").write_text(json.dumps({"schema": 2, "project_name": "alpha"}))

    def release(self, package_id, version, *secret_ids, folder="releases"):
        root = self.workspace / folder / package_id / version
        root.mkdir(parents=True)
        (root / "module.yaml").write_text(
            json.dumps({"secrets": [{"id": item, "source": "user"} for item in secret_ids]})
        )

    def test_each_released_package_keeps_the_value_that_it_used(self):
        self.release("n8n", "1.0.0", "postgres_password", "old_key")
        self.release("n8n", "2.0.0", "postgres_password")
        self.release("forgejo", "1.0.0", "postgres_password")
        stored = {"postgres_password": "shared", "old_key": "for a safety point", "__vpsmith_github_pat": "token"}
        merge_secret_values(self.workspace, None, stored)
        self.assertEqual(migrate_project(self.workspace), 2)
        self.assertEqual(load_state(self.workspace).schema, 4)
        values = {name: load_optional_secrets(self.workspace, name, stored) for name in ("n8n", "forgejo", "later")}
        self.assertEqual(
            values,
            {
                "n8n": {"postgres_password": "shared", "old_key": "for a safety point"},
                "forgejo": {"postgres_password": "shared"},
                "later": {},  # a package that comes later gets a value of its own
            },
        )
        self.assertEqual(load_optional_secrets(self.workspace, None, stored), {"__vpsmith_github_pat": "token"})

    def test_an_installed_package_without_its_release_folder_keeps_its_values(self):
        refs = [{"id": name, "version": "2.0.0", "release_tag": f"vpsmith/{name}/2.0.0"} for name in ("core", "n8n")]
        target = {"host": "203.0.113.5", "core": refs[0], "apps": refs[1:]}
        state = {"schema": 2, "project_name": "alpha", "target": target}
        (self.workspace / "state.json").write_text(json.dumps(state))
        self.release("n8n", "1.0.0", "old_key")
        self.release("n8n", "2.0.0", "new_key", folder="release-observations")
        self.release("packages", "core", "admin_password", folder="repo")  # only its draft is there
        self.release("n8n", ".2.0.0.new")
        (self.workspace / "releases/n8n/.2.0.0.new/module.yaml").write_text("")  # the rest of an interrupted copy
        stored = {name: f"value of {name}" for name in ("old_key", "new_key", "admin_password")}
        merge_secret_values(self.workspace, None, stored)
        migrate_project(self.workspace)
        n8n = {name: stored[name] for name in ("old_key", "new_key")}
        self.assertEqual(load_optional_secrets(self.workspace, "n8n", stored), n8n)
        self.assertEqual(
            load_optional_secrets(self.workspace, "core", stored), {"admin_password": stored["admin_password"]}
        )

    def test_a_project_without_secrets_only_changes_its_format(self):
        self.assertEqual(migrate_project(self.workspace), 2)
        self.assertEqual([path.name for path in self.workspace.glob("*") if path.is_file()], ["state.json"])

    def test_secrets_that_cannot_be_read_stop_the_upgrade_and_change_nothing(self):
        self.release("n8n", "1.0.0", "postgres_password")
        (self.workspace / "secrets.age").write_text("damaged")
        with self.assertRaisesRegex(FormatError, "Could not upgrade the secrets"):
            migrate_project(self.workspace)
        self.assertEqual(json.loads((self.workspace / "state.json").read_text())["schema"], 2)


if __name__ == "__main__":
    unittest.main()
