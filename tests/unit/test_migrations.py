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
from vpsmith.platform.state import load_state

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
        (self.workspace / "state.json").write_text(json.dumps({"schema": 2, "project_name": "alpha"}))

    def test_a_current_or_unreadable_project_is_left_to_the_state_validation(self):
        self.assertIsNone(migrate_project(self.workspace))
        set_schema(self.workspace, "2")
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
        set_schema(self.workspace, 3)
        with self.assertRaisesRegex(FormatError, "neueren VPSmith-Version.*Format 3.*bis Format 2"):
            migrate_project(self.workspace)
        set_schema(self.workspace, 1)
        with self.assertRaisesRegex(FormatError, "Format 1, das diese VPSmith-Version nicht mehr liest"):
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
        with self.assertRaisesRegex(FormatError, "Dokument stammt von einer neueren"):
            upgrade_document({"schema": 3}, 2, steps, "Dokument")

    def test_snapshots_and_packages_of_a_newer_version_name_the_reason(self):
        with self.assertRaisesRegex(BackupError, "Sicherheitspunkt stammt von einer neueren"):
            BackupManager._validate_manifest_dict({"schema": INTERNAL_SNAPSHOT_SCHEMA + 1})
        with self.assertRaisesRegex(PackageError, "module.yaml stammt von einer neueren"):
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
        self.assertEqual(load_state(opened.path).schema, 2)
        self.store.close()  # sealed in the current format
        self.assertIsNone(self.store.open("alpha", PASSWORD).migrated_from)

    def test_a_newer_project_is_refused_and_leaves_no_workspace(self):
        project = self.store.open("alpha", PASSWORD)
        set_schema(project.path, 3)
        self.store.close()
        with self.assertRaisesRegex(ContainerError, "neueren VPSmith-Version"):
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


if __name__ == "__main__":
    unittest.main()
