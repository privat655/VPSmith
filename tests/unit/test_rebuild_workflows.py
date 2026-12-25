"""The rebuild guards of apply and safety points, "Alle sichern", "Alle prüfen" and a moved connection."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vpsmith.platform import workflows
from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.backup import BackupError, SnapshotUnhealthy
from vpsmith.platform.history import HistoryEntry, append_history
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.workspace import WorkspaceError


def ref(package_id, version="1.0.0"):
    return PackageRef(package_id, version, f"vpsmith/{package_id}/{version}")


def package(package_id, version="1.0.0", kind="app", paths=("/srv/data",)):
    return SimpleNamespace(id=package_id, version=version, kind=kind, persistent_paths=paths)


class RebuildWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = TargetState("203.0.113.20", bootstrap_complete=True, core=ref("core-x"), apps=(ref("app-y"),))
        self.created = []
        self.project = SimpleNamespace(
            path=self.path,
            state=State("p", source=GitSource("local"), target=target),
            installed=(target.core, *target.apps),
            installed_release=lambda package_id: package(package_id, kind="core" if package_id == "core-x" else "app"),
            backups=lambda emit=None: SimpleNamespace(create=self.create),
        )
        for operation, package_id in (("bootstrap", "core-x"), ("apply", "core-x"), ("apply", "app-y")):
            self.record(operation, package_id)

    def record(self, operation, package_id):
        append_history(self.path, HistoryEntry("0" * 32, operation, package_id, "1.0.0", "success", 0, "logs/x.log"))

    def create(self, released):
        if released.id == "core-x":
            raise BackupError("core-x ließ sich vor dem Sicherheitspunkt nicht stoppen")
        self.created.append(released.id)

    def test_an_ordinary_target_allows_updates_and_safety_points(self):
        workflows.check_apply(self.project, package("app-y", "2.0.0"))
        workflows.check_snapshot(self.project, "app-y")

    def test_a_rebuilt_target_gets_the_core_and_then_each_installed_version_back_first(self):
        self.record("bootstrap", "core-x")
        with self.assertRaisesRegex(WorkspaceError, "zuerst den Core core-x"):
            workflows.check_apply(self.project, package("app-y"))
        with self.assertRaisesRegex(WorkspaceError, "installierte Version 1.0.0 von core-x"):
            workflows.check_apply(self.project, package("core-x", "1.1.0", kind="core"))
        with self.assertRaisesRegex(WorkspaceError, "läuft auf diesem Ziel noch nicht"):
            workflows.check_snapshot(self.project, "core-x")
        workflows.check_apply(self.project, package("core-x", kind="core"))
        self.record("apply", "core-x")
        with self.assertRaisesRegex(WorkspaceError, "installierte Version 1.0.0 von app-y"):
            workflows.check_apply(self.project, package("app-y", "2.0.0"))
        workflows.check_apply(self.project, package("app-y"))
        workflows.check_snapshot(self.project, "core-x")

    def test_nothing_is_applied_or_saved_before_the_bootstrap_check(self):
        self.project.state = State("p", target=TargetState("203.0.113.20", core=ref("core-x")))
        for check in (
            lambda: workflows.check_apply(self.project, package("core-x", kind="core")),
            lambda: workflows.check_snapshot(self.project, "core-x"),
        ):
            with self.assertRaisesRegex(WorkspaceError, "Bootstrap"):
                check()

    def test_alle_sichern_saves_every_package_with_data_and_names_the_failures(self):
        lines = []
        outcome = workflows.snapshot_all(self.project, lines.append)
        self.assertEqual(self.created, ["app-y"])  # a failing Core does not stop the app
        self.assertEqual((outcome.status, outcome.retry_action), ("failed", "/internal-snapshots"))
        self.assertIn("core-x", outcome.error)
        self.assertTrue(any("nicht stoppen" in line for line in lines))
        self.project.installed_release = lambda package_id: package(package_id, paths=())
        self.created.clear()
        self.assertEqual(workflows.snapshot_all(self.project, lines.append).status, "success")
        self.assertEqual(self.created, [])  # packages without persistent paths need no safety point

    def test_alle_sichern_keeps_the_safety_point_of_a_package_that_does_not_run_again(self):
        def ailing(released):
            if released.id == "app-y":
                raise SnapshotUnhealthy("app-y 1.0.0 bestand die Prüfung nicht; der Sicherheitspunkt bleibt.")
            self.created.append(released.id)

        self.project.backups = lambda emit=None: SimpleNamespace(create=ailing)
        lines = []
        outcome = workflows.snapshot_all(self.project, lines.append)
        self.assertEqual(self.created, ["core-x"])
        self.assertEqual((outcome.status, outcome.partial, outcome.retry_action), ("failed", True, None))
        self.assertEqual(outcome.error, "gesichert, aber Neustart oder Prüfung fehlgeschlagen: app-y")
        self.assertTrue(any("der Sicherheitspunkt bleibt" in line for line in lines))
        # A safety point that could not be made at all outweighs one that was made.
        self.project.backups = lambda emit=None: SimpleNamespace(
            create=lambda released: (self.create(released), ailing(released))
        )
        outcome = workflows.snapshot_all(self.project, lines.append)
        self.assertEqual(
            (outcome.status, outcome.partial, outcome.retry_action), ("failed", False, "/internal-snapshots")
        )
        self.assertEqual(
            outcome.error,
            "Sicherheitspunkt fehlgeschlagen: core-x; gesichert, aber Neustart oder Prüfung fehlgeschlagen: app-y",
        )

    def test_moving_the_connection_needs_a_known_host_key_and_a_working_new_connection(self):
        old, new = AnsibleTarget("203.0.113.20", "vpsmith"), AnsibleTarget("198.51.100.7", "vpsmith")
        self.project.target, self.project.retarget = old, mock.Mock()
        with mock.patch.object(workflows, "run_playbook") as ping:
            with mock.patch.object(workflows, "known_host_fingerprints", return_value=()):
                with self.assertRaisesRegex(WorkspaceError, "kein Host-Key bekannt"):
                    workflows.move_connection(self.project, new, lambda line: None)
            ping.assert_not_called()  # nothing reaches the new address without a key to compare
            ping.return_value = SimpleNamespace(returncode=255)
            with mock.patch.object(workflows, "known_host_fingerprints", return_value=("SHA256:known",)):
                outcome = workflows.move_connection(self.project, new, lambda line: None)
        self.assertEqual((outcome.status, outcome.exit_code), ("failed", 255))
        self.assertIn("behält die bisherige", outcome.error)
        self.project.retarget.assert_not_called()

    def test_alle_pruefen_reports_an_unloadable_release_and_still_checks_the_others(self):
        lines, checked = [], []

        def direct(project, released, operation, emit):
            checked.append((released.id, operation))
            return SimpleNamespace(status="success")

        with mock.patch.object(workflows, "direct_operation", side_effect=direct):
            outcome = workflows.validate_all(self.project, [package("app-y")], lines.append, unavailable=("core-x",))
        self.assertEqual(checked, [("app-y", "validate")])
        self.assertEqual((outcome.status, outcome.error), ("failed", "Prüfung fehlgeschlagen: core-x"))
        self.assertTrue(any("core-x: Freigabe nicht verfügbar, nicht prüfbar" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
