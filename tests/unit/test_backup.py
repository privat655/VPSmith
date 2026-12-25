import functools
import io
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.backup import BackupError, BackupTools, SnapshotUnhealthy, backup_required_for_update
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.lifecycle import ApplicationLifecycle, LifecycleError
from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.runner import OperationContext, OperationResult, RunnerError, run_operation
from vpsmith.platform.state import save_state

TARGET = AnsibleTarget("203.0.113.5", "vpsmith", 22)


def fake_runner(statuses=None, calls=None):
    def runner(context, package, operation, inputs=None):
        if calls is not None:
            calls.append(operation)
        status = statuses.pop(0) if statuses else "success"
        return OperationResult(
            operation_id="x" * 32,
            operation=operation,
            status=status,
            exit_code=0 if status == "success" else 1,
            log_path=Path("/tmp/log"),
        )

    return runner


def tar_bytes(*members) -> bytes:
    """A tar archive of ``members``, with its end mark."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for member in members:
            archive.addfile(member)
    return data.getvalue()


def byte_stream(content: bytes):
    """A tools.stream stand-in whose output is ``content``."""

    @contextmanager
    def stream(argv):
        yield io.BytesIO(content)

    return stream


def tar_stream(*members):
    """A tools.stream stand-in whose output is a tar archive of ``members``."""
    return byte_stream(tar_bytes(*members))


@dataclass(frozen=True)
class Release:
    """A package version that `write` puts in the release cache of a project."""

    package_id: str
    version: str
    kind: str = "core"
    persistent: tuple[str, ...] = ()
    artifacts: tuple[str, ...] | None = None
    secrets: tuple[str, ...] = ()

    def write(self, data_dir: Path):
        package_path = data_dir / "releases" / self.package_id / self.version
        (package_path / "ansible").mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema": 1,
            "id": self.package_id,
            "kind": self.kind,
            "version": self.version,
            "display_name": self.package_id,
            "inputs": [],
            "secrets": [{"id": secret, "source": "generated"} for secret in self.secrets],
            "persistent_paths": list(self.persistent),
        }
        if self.kind == "core":
            manifest["platform"] = {"os": "ubuntu", "release": "26.04", "arch": "amd64"}
        else:
            manifest["core"] = "core-test"
            manifest["requires"] = []
        if self.artifacts is not None:
            manifest["backup_artifact_paths"] = list(self.artifacts)
        playbooks = ["apply", "validate", "remove"] if self.kind == "app" else ["apply", "validate"]
        if self.artifacts is not None:
            playbooks.append("backup")
        for name in playbooks:
            (package_path / "ansible" / f"{name}.yml").write_text("---\n- name: noop\n", encoding="utf-8")
        if self.kind == "core":
            (package_path / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")
        (package_path / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        from dataclasses import replace

        from vpsmith.platform.manifest import load_package

        return replace(
            load_package(package_path),
            release_tag=f"vpsmith/{self.package_id}/{self.version}",
            release_commit="a" * 40,
        )


class RecordingExecute:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.calls = []

    def __call__(self, argv, **kwargs):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        self._materialize(argv)
        stdout = "age1fake0000000000000000000000000000000000000000000000\n" if argv[:1] == ["age-keygen"] else ""
        return subprocess.CompletedProcess(argv, self.returncode, stdout=stdout, stderr="")

    @staticmethod
    def _materialize(argv):
        for flag in ("-cf", "-o", "--output", "-y"):
            if flag in argv:
                Path(argv[argv.index(flag) + 1]).touch()


class TransferAutomationTests(unittest.TestCase):
    def test_target_archives_are_written_to_disk_not_a_tmpfs(self):
        automation = Path(__file__).resolve().parents[2] / "automation"
        for name in ("backup.yml", "fetch_artifacts.yml", "restore.yml"):
            with self.subTest(playbook=name):
                play = yaml.safe_load((automation / name).read_text(encoding="utf-8"))[0]
                self.assertEqual(play["environment"], {"TMPDIR": "/var/tmp"})
                tempfiles = [
                    task["ansible.builtin.tempfile"] for task in play["tasks"] if "ansible.builtin.tempfile" in task
                ]
                self.assertTrue(tempfiles)
                self.assertTrue(all("path" not in task for task in tempfiles))


class BackupContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "open" / "project"
        self.backups = Path(self._tmp.name) / "backups" / "project"
        (self.data_dir / "age").mkdir(parents=True)
        (self.data_dir / "age" / "identity.txt").write_text("fake identity\n", encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def manager(self, execute, operation_runner=None, stream=None):
        tools = BackupTools(
            execute=execute,
            stream=stream or tar_stream(),
            operation_runner=operation_runner or fake_runner(["success"]),
        )
        return BackupManager(self.data_dir, TARGET, backups=self.backups, tools=tools)

    def test_backup_required_for_update_only_with_persistent_paths_and_version_change(self):
        installed = Release("app", "1.0.0", kind="app", persistent=("/srv/a",)).write(self.data_dir)
        candidate = Release("app", "2.0.0", kind="app", persistent=("/srv/a",)).write(self.data_dir)
        self.assertTrue(backup_required_for_update(installed, candidate))
        self.assertFalse(backup_required_for_update(installed, installed))
        same_version = Release("app", "1.0.0", kind="app").write(self.data_dir)
        self.assertFalse(backup_required_for_update(installed, same_version))
        plain = Release("plain", "1.0.0", kind="app").write(self.data_dir)
        self.assertFalse(backup_required_for_update(installed, plain))
        self.assertFalse(backup_required_for_update(None, candidate))

    def test_create_requires_release_identity(self):
        package = Release("core", "1.0.0").write(self.data_dir)
        from dataclasses import replace

        bare = replace(package, release_tag=None)
        with self.assertRaisesRegex(BackupError, "verified project release"):
            self.manager(RecordingExecute()).create(bare)

    def test_module_backup_requires_declared_contract(self):
        package = Release("app", "1.0.0", kind="app").write(self.data_dir)
        execute = RecordingExecute()
        with self.assertRaisesRegex(BackupError, "does not implement an app export"):
            self.manager(execute).create_module_backup(package)
        self.assertEqual(execute.calls, [])

    def test_module_backup_without_artifacts_fails(self):
        package = Release("app", "1.0.0", kind="app", artifacts=("/srv/out.tar",)).write(self.data_dir)
        execute = RecordingExecute(returncode=2)
        with self.assertRaisesRegex(BackupError, "App-Export"):
            self.manager(execute, operation_runner=fake_runner(["failed"])).create_module_backup(package)

    def test_export_secrets_requires_package_playbook(self):
        package = Release("app", "1.0.0", kind="app").write(self.data_dir)
        execute = RecordingExecute()
        with self.assertRaisesRegex(BackupError, "does not implement secrets recovery"):
            self.manager(execute).export_secrets(package)
        self.assertEqual(execute.calls, [])

    def test_export_secrets_uses_private_remote_directory_and_cleans_up_after_failure(self):
        package = Release("app", "1.0.0", kind="app").write(self.data_dir)
        (package.path / "ansible" / "export-secrets.yml").write_text("---\n- name: noop\n", encoding="utf-8")
        automation, received = [], []

        def runner(context, package, operation, inputs=None):
            received.append(dict(inputs))
            return OperationResult("x" * 32, operation, "failed", 1, Path("/tmp/log"))

        def fake_automation(_context, name, values):
            automation.append((name, values))

        from unittest import mock

        with (
            mock.patch("vpsmith.platform.backup_manager.run_automation", side_effect=fake_automation),
            self.assertRaisesRegex(BackupError, "Secrets-Rückholung"),
        ):
            self.manager(RecordingExecute(), operation_runner=runner).export_secrets(package)
        remote = received[0]["vpsmith_export_secrets_remote"]
        self.assertFalse(remote.startswith("/tmp/"))
        self.assertEqual([name for name, _ in automation], ["private_dir.yml", "fetch_file.yml"])
        self.assertEqual(automation[0][1]["vpsmith_private_dir"], str(Path(remote).parent))
        self.assertEqual(automation[1][1]["vpsmith_file_remote"], remote)

    def test_export_secrets_keeps_a_stored_value_that_is_different_on_the_target(self):
        from unittest import mock

        package = Release("app", "1.0.0", kind="app", secrets=("admin", "db", "key")).write(self.data_dir)
        (package.path / "ansible" / "export-secrets.yml").write_text("---\n- name: noop\n", encoding="utf-8")
        manager, merged = self.manager(RecordingExecute()), []
        with (
            mock.patch.object(manager, "_recovered_secrets", return_value={"db": "from-target", "key": "same"}),
            mock.patch(
                "vpsmith.platform.backup_manager.load_optional_secrets", return_value={"db": "stored", "key": "same"}
            ),
            mock.patch(
                "vpsmith.platform.backup_manager.merge_secret_values",
                side_effect=lambda _data_dir, values, **_tools: merged.append(values),
            ),
        ):
            result = manager.export_secrets(package)
            replaced = manager.export_secrets(package, replace=True)
        self.assertEqual((result.recovered, result.unavailable, result.kept), (("key",), ("admin",), ("db",)))
        self.assertEqual((replaced.recovered, replaced.unavailable, replaced.kept), (("db", "key"), ("admin",), ()))
        self.assertEqual(merged, [{"key": "same"}, {"db": "from-target", "key": "same"}])

    def test_internal_snapshot_is_encrypted_and_restricted(self):
        package = Release("core", "1.0.0").write(self.data_dir)
        execute = RecordingExecute()
        destination = self.manager(execute).create(package)

        self.assertTrue(destination.is_file())
        self.assertLessEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertIn("backups", str(destination))
        argv_joined = "\n".join(" ".join(call) for call in execute.calls)
        self.assertIn("zstd", argv_joined)
        self.assertIn("age --recipient", argv_joined)
        self.assertNotIn("backup.yml", argv_joined)

    def test_a_failing_installed_release_keeps_its_safety_point_and_reports_it(self):
        package = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        for operation in ("stop", "start"):
            (package.path / "ansible" / f"{operation}.yml").write_text("---\n- name: x\n", encoding="utf-8")
        for failing, statuses in (("start", ["success", "failed"]), ("validate", ["success", "success", "failed"])):
            with self.subTest(failing=failing):
                lines = []

                def manager(statuses=statuses, lines=lines):
                    tools = BackupTools(
                        execute=RecordingExecute(),
                        stream=tar_stream(),
                        operation_runner=fake_runner(list(statuses)),
                        output_callback=lines.append,
                    )
                    return BackupManager(self.data_dir, TARGET, backups=self.backups, tools=tools)

                kept = manager().create(package, cause="update")
                self.assertTrue(kept.is_file())
                self.assertIn("der Sicherheitspunkt bleibt, das Update folgt", "".join(lines))
                # Manually, too: an ailing package needs its data saved before it is repaired.
                with self.assertRaisesRegex(SnapshotUnhealthy, "^app 1.0.0 .*; der Sicherheitspunkt bleibt"):
                    manager().create(package)
                archives = sorted((self.backups / "internal").iterdir())
                self.assertEqual(len(archives), 2)
                self.assertEqual({entry.name for entry in manager().snapshots()}, {path.name for path in archives})
                for archive in archives:
                    archive.unlink()

    def test_the_update_of_a_release_failing_validation_is_applied(self):
        from unittest import mock

        from vpsmith.platform import workflows

        core = Release("core-test", "1.0.0").write(self.data_dir)
        old = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        new = Release("app", "1.0.1", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        target = TargetState(host="h", bootstrap_complete=True, core=package_ref(core), apps=(package_ref(old),))
        save_state(self.data_dir, State(project_name="project", target=target))
        calls = []

        def runner(context, package, operation, inputs=None):
            calls.append(f"{operation}@{package.version}")
            failing = operation == "validate" and package.version == "1.0.0"
            return fake_runner(["failed" if failing else "success"])(context, package, operation)

        tools = BackupTools(execute=RecordingExecute(), stream=tar_stream(), operation_runner=runner)
        manager = BackupManager(self.data_dir, TARGET, backups=self.backups, tools=tools)
        project = mock.Mock(path=self.data_dir, target=TARGET)
        project.installed_release.return_value = old
        project.backups.return_value = manager
        lifecycle = functools.partial(ApplicationLifecycle, operation_runner=runner)
        with mock.patch.object(workflows, "ApplicationLifecycle", lifecycle):
            outcome = workflows.apply_package(project, new, {}, lambda line: None)

        self.assertEqual(outcome.status, "success")
        self.assertTrue(outcome.snapshot)
        self.assertTrue(outcome.started)
        self.assertEqual(calls, ["validate@1.0.0", "apply@1.0.1", "validate@1.0.1"])
        self.assertEqual(len(list((self.backups / "internal").iterdir())), 1)

    def test_an_update_whose_safety_point_fails_says_that_it_did_not_run(self):
        from unittest import mock

        from vpsmith.platform import workflows

        old = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        new = Release("app", "1.0.1", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        project = mock.Mock(path=self.data_dir, target=TARGET)
        project.installed_release.return_value = old
        project.backups.return_value.create.side_effect = BackupError(
            "app ließ sich vor dem Sicherheitspunkt nicht stoppen"
        )
        with (
            mock.patch.object(workflows, "ApplicationLifecycle") as lifecycle,
            self.assertRaisesRegex(BackupError, "Pflicht-Sicherheitspunkt fehlgeschlagen, das Update lief nicht: app"),
        ):
            workflows.apply_package(project, new, {}, lambda line: None)
        lifecycle.assert_not_called()

    def test_internal_snapshot_stops_and_restarts_app_with_paths(self):
        package = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        (package.path / "ansible" / "stop.yml").write_text("---\n- name: stop\n", encoding="utf-8")
        (package.path / "ansible" / "start.yml").write_text("---\n- name: start\n", encoding="utf-8")
        save_state(
            self.data_dir,
            State(
                project_name="project",
                target=TargetState(host="h", bootstrap_complete=True, apps=(package_ref(package),)),
            ),
        )
        execute = RecordingExecute()
        operations = []
        destination = self.manager(execute, operation_runner=fake_runner(calls=operations)).create(package)

        self.assertTrue(destination.is_file())
        joined = [" ".join(call) for call in execute.calls]
        self.assertIn("backup.yml", "\n".join(joined))
        self.assertEqual(operations, ["stop", "start", "validate"])

    def test_preserve_keeps_the_data_of_a_stopped_package_before_its_removal(self):
        package = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        (package.path / "ansible" / "stop.yml").write_text("---\n- name: stop\n", encoding="utf-8")
        save_state(
            self.data_dir,
            State(
                project_name="project",
                target=TargetState(host="h", bootstrap_complete=True, apps=(package_ref(package),)),
            ),
        )
        operations = []
        destination = self.manager(RecordingExecute(), operation_runner=fake_runner(calls=operations)).preserve(package)
        self.assertTrue(destination.is_file())
        self.assertEqual(operations, ["stop"])  # it stays stopped: the removal follows
        # A safety point that cannot be archived starts the package again, and nothing is removed.
        operations.clear()
        failing = self.manager(RecordingExecute(returncode=1), operation_runner=fake_runner(calls=operations))
        with self.assertRaisesRegex(BackupError, "fehlgeschlagen, nichts wurde entfernt"):
            failing.preserve(package)
        self.assertEqual(operations, ["stop", "start"])

    def test_storage_member_validation_enforces_declared_paths(self):
        info = tarfile.TarInfo("srv/data/file.txt")
        BackupManager._validate_storage_member(info, ("/srv/data",))
        for name in ("/etc/passwd", "srv/other/file", "../escape"):
            with self.subTest(name=name), self.assertRaises(BackupError):
                BackupManager._validate_storage_member(tarfile.TarInfo(name), ("/srv/data",))
        with self.assertRaises(BackupError):
            empty = tarfile.TarInfo("etc/passwd")
            empty.type = tarfile.SYMTYPE
            empty.linkname = "/etc/shadow"
            BackupManager._validate_storage_member(empty, ("/srv/data",))

    def test_storage_validation_rejects_link_chains_in_any_member_order(self):
        def link(name, target):
            member = tarfile.TarInfo(name)
            member.type, member.linkname = tarfile.SYMTYPE, target
            return member

        chained = [link("srv/data/s2", "sub/s1/.."), link("srv/data/sub/s1", "..")]
        through = [link("srv/data/l", "sub"), tarfile.TarInfo("srv/data/l/file")]
        for members in (chained, list(reversed(chained)), through):
            with self.subTest(members=[member.name for member in members]):
                links = {member.name for member in members if member.issym()}
                with self.assertRaisesRegex(BackupError, "chained link|below a link"):
                    for member in members:
                        BackupManager._validate_storage_member(member, ("/srv/data",), links)
        plain = [tarfile.TarInfo("srv/data/f"), link("srv/data/l", "f"), link("srv/data/d/l2", "../f")]
        links = {member.name for member in plain if member.issym()}
        for member in plain:
            BackupManager._validate_storage_member(member, ("/srv/data",), links)

    def test_storage_validation_rejects_a_damaged_header_that_gnu_tar_goes_past(self):
        # GNU tar skips a damaged header and extracts the members after it; tarfile alone would stop there in silence.
        shown, hidden = tarfile.TarInfo("srv/data/shown"), tarfile.TarInfo("srv/elsewhere/hidden")
        damaged = tar_bytes(shown)[:512] + b"x" * 512 + tar_bytes(hidden)
        for content, accepted in ((tar_bytes(shown), True), (damaged, False)):
            with self.subTest(accepted=accepted):
                manager = self.manager(RecordingExecute(), stream=byte_stream(content))
                if accepted:
                    manager._validate_storage_archive(Path("storage.tar.zst"), ("/srv/data",))
                else:
                    with self.assertRaisesRegex(BackupError, "storage archive is invalid"):
                        manager._validate_storage_archive(Path("storage.tar.zst"), ("/srv/data",))

    def test_storage_validation_rejects_sparse_members_that_gnu_tar_names_differently(self):
        # GNU tar takes the name of such a member from "GNU.sparse.name", also if "path" comes after it.
        renamed, sparse = tarfile.TarInfo("srv/data/file"), tarfile.TarInfo("srv/data/file")
        renamed.pax_headers = {"GNU.sparse.name": "srv/elsewhere/file", "path": "srv/data/file"}
        sparse.sparse = [(0, 0)]
        for member in (renamed, sparse):
            with self.subTest(pax=sorted(member.pax_headers)), self.assertRaisesRegex(BackupError, "unsupported"):
                BackupManager._validate_storage_member(member, ("/srv/data",))

    def test_creation_rejects_unrestorable_content_before_publishing(self):
        package = Release("app", "1.0.0", kind="app", persistent=("/srv/data",)).write(self.data_dir)
        for operation in ("stop", "start"):
            (package.path / "ansible" / f"{operation}.yml").write_text("- hosts: managed\n  tasks: []\n")
        for kind in (tarfile.FIFOTYPE, tarfile.SYMTYPE):
            with self.subTest(kind=kind):
                recorded, calls = RecordingExecute(), []
                member = tarfile.TarInfo("srv/data/entry")
                member.type, member.linkname = kind, "/srv/data/file"

                with self.assertRaisesRegex(BackupError, "unsupported file type|unsafe link"):
                    self.manager(recorded, fake_runner(calls=calls), tar_stream(member)).create(package, cause="update")
                self.assertEqual(calls, ["stop", "start"])
                self.assertEqual(list((self.backups / "internal").iterdir()), [])
                self.assertFalse(any(argv[0] == "age" for argv in recorded.calls))

    def test_installed_path_ownership_blocks_apply_restore_and_remove(self):
        core = Release("core-test", "1.0.0").write(self.data_dir)
        old = Release("app-a", "1.0.0", kind="app", persistent=("/srv/shared/reused",)).write(self.data_dir)
        current = Release("app-a", "2.0.0", kind="app", persistent=("/srv/shared/current",)).write(self.data_dir)
        artifact = self.data_dir / "snapshot.age"
        artifact.touch()
        manifest = dict(
            package_id=old.id,
            package_version=old.version,
            release_tag=old.release_tag,
            release_commit=old.release_commit,
            kind=old.kind,
            persistent_paths=list(old.persistent_paths),
            inputs={},
            created_at="2026-09-15T00:00:00+00:00",
            cause="update",
        )
        for path in ("/srv/shared/reused", "/srv/shared/reused/child", "/srv/shared"):
            with self.subTest(path=path):
                other = Release("app-b", "1.0.0", kind="app", persistent=(path,)).write(self.data_dir)
                save_state(
                    self.data_dir,
                    State(
                        project_name="project",
                        target=TargetState(host="h", core=package_ref(core), apps=(package_ref(old),)),
                    ),
                )
                execute = RecordingExecute()
                with self.assertRaisesRegex(RunnerError, "overlaps installed package app-a"):
                    run_operation(OperationContext(self.data_dir, TARGET, execute=execute), other, "apply")
                self.assertEqual(execute.calls, [])
                save_state(
                    self.data_dir,
                    State(
                        project_name="project",
                        target=TargetState(
                            host="h", core=package_ref(core), apps=(package_ref(current), package_ref(other))
                        ),
                    ),
                )
                tools = BackupTools(release_resolver=lambda pid, version, tag: old if version == "1.0.0" else current)
                manager = BackupManager(self.data_dir, TARGET, backups=self.backups, tools=tools)
                with self.assertRaisesRegex(BackupError, "overlaps installed package app-b"):
                    manager._restore_plan(artifact, manifest)
                save_state(
                    self.data_dir,
                    State(
                        project_name="project",
                        target=TargetState(
                            host="h", core=package_ref(core), apps=(package_ref(old), package_ref(other))
                        ),
                    ),
                )
                calls = []
                with self.assertRaisesRegex(LifecycleError, "overlaps installed package app-b"):
                    ApplicationLifecycle(self.data_dir, TARGET, operation_runner=fake_runner(calls=calls)).run(
                        old, "remove", destructive_confirmed=True
                    )
                self.assertEqual(calls, [])

    def test_manifest_schema_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text('{"schema": 1}\n', encoding="utf-8")
            with self.assertRaises(BackupError):
                BackupManager._read_manifest(manifest)

    def test_snapshot_extraction_accepts_each_expected_member_exactly_once(self):
        artifact = self.backups / "internal" / "app-1.0.0-x.tar.age"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"encrypted")
        manifest, other = tarfile.TarInfo("manifest.json"), tarfile.TarInfo("extra")
        for members in ((manifest, manifest), (manifest, other)):
            with self.subTest(members=[member.name for member in members]):
                manager = self.manager(RecordingExecute(), stream=tar_stream(*members))
                with self.assertRaisesRegex(BackupError, "unexpected content"):
                    manager._extract_snapshot(artifact, Path(self._tmp.name) / "contents")


def package_ref(package):
    return PackageRef.with_inputs(package.id, package.version, package.release_tag, {})


if __name__ == "__main__":
    unittest.main()
