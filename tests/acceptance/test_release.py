"""Local acceptance for the released product flow without a live VPS.

Runs the full Studio core loop with real age, git, tar and zstd: project
container lifecycle, project file export/import, project repository, release
tags, release materialization, release-gated apply with a recorded Ansible
executor, safety points before updates and their restore, and the rebuild of
a lost VPS in the same project. Missing tools fail the acceptance gate explicitly.
"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "http"))

from support import ansible_vars

from vpsmith.platform import workflows
from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.backup import BackupError, BackupTools
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.containers import ContainerError, ContainerStore
from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository
from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import load_package
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.overview import GitSummary, OverviewFacts, next_action, rebuild
from vpsmith.platform.releases import ReleaseRef, ReleaseSource, create_release, list_releases, materialize_release
from vpsmith.platform.runner import OperationContext, OperationResult, RunnerError, run_operation
from vpsmith.platform.secrets import ensure_local_age_identity
from vpsmith.platform.state import load_state, save_state
from vpsmith.platform.workspace import Workspace, WorkspaceError

PASSWORD = "correct horse battery staple"
CORE_MANIFEST = {
    "schema": 1,
    "id": "core-acceptance",
    "kind": "core",
    "version": "1.0.0",
    "display_name": "Acceptance Core",
    "platform": {"os": "ubuntu", "release": "26.04", "arch": "amd64"},
    "inputs": [{"id": "domain", "type": "string", "required": True}],
    "secrets": [],
    "persistent_paths": ["/srv/vpsmith/core-acceptance"],
}


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def write_core_package(repo: Path):
    package = repo / "packages" / "core-acceptance"
    (package / "ansible").mkdir(parents=True, exist_ok=True)
    (package / "module.yaml").write_text(yaml.safe_dump(CORE_MANIFEST), encoding="utf-8")
    for name in ("apply.yml", "validate.yml", "stop.yml", "start.yml"):
        (package / "ansible" / name).write_text("---\n- name: noop\n", encoding="utf-8")
    (package / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")


def write_min_core_package(repo: Path):
    """A core without persistent paths: internal snapshots skip the SSH automation step."""
    package = repo / "packages" / "core-min"
    (package / "ansible").mkdir(parents=True, exist_ok=True)
    manifest = dict(CORE_MANIFEST, id="core-min", persistent_paths=[])
    (package / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    for name in ("apply.yml", "validate.yml"):
        (package / "ansible" / name).write_text("---\n- name: noop\n", encoding="utf-8")
    (package / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")


def recorded_operation_runner(context, package, operation, inputs=None):
    return OperationResult(
        operation_id="a" * 32,
        operation=operation,
        status="success",
        exit_code=0,
        log_path=Path("/tmp/log"),
    )


def apply_core(project, package, emit):
    """Apply the Core with the domain of these tests. Give the outcome."""
    return workflows.apply_package(project, package, {"domain": "a.test"}, emit)


def restore_snapshot(backups, name, *, save_current=False):
    """Restore the safety point and then mark it as restored, as Studio does."""
    backups.restore(backups.snapshot(name), expected_package_id="core-acceptance", save_current=save_current)
    backups.mark_restored(backups.snapshot(name))


class RecordedServer:
    """A VPS as a directory: ansible-playbook is recorded, its archives and data are real.

    Package ``apply`` initializes an empty data directory, ``validate`` needs it, and the platform's
    ``backup.yml``/``restore.yml`` archive and replace persistent paths with real tar and zstd.
    """

    _popen, _run = staticmethod(subprocess.Popen), staticmethod(subprocess.run)

    def __init__(self, root: Path):
        self.root = root
        self.playbooks = []

    def __enter__(self):
        self._patches = (
            mock.patch.object(subprocess, "Popen", self.popen),
            mock.patch.object(subprocess, "run", self.run),
        )
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in self._patches:
            patch.stop()

    def popen(self, argv, **kwargs):
        if Path(os.fspath(argv[0])).name != "ansible-playbook":
            return self._popen(argv, **kwargs)
        return _Finished(self.play(argv))

    def run(self, argv, **kwargs):
        if Path(os.fspath(argv[0])).name != "ansible-playbook":
            return self._run(argv, **kwargs)
        return subprocess.CompletedProcess(argv, self.play(argv), stdout="", stderr="")

    def play(self, argv) -> int:
        playbook, values = Path(os.fspath(argv[-1])), ansible_vars(argv)
        self.playbooks.append(playbook.name)
        paths = [path.lstrip("/") for path in values.get("vpsmith_persistent_paths", ())]
        data = self.root / "srv" / "vpsmith" / "core-acceptance"
        if playbook.name == "backup.yml":
            subprocess.run(
                ["tar", "--zstd", "-C", self.root, "-cf", values["vpsmith_archive_local"], *paths], check=True
            )
        elif playbook.name == "restore.yml":
            self.replace_paths(paths, values)
        elif playbook.name == "apply.yml" and not data.exists():
            data.mkdir(parents=True)
            (data / "state.txt").write_text("fresh\n", encoding="utf-8")
        elif playbook.name == "validate.yml" and not data.is_dir():
            return 2
        return 0

    def replace_paths(self, paths, values):
        """Delete the persistent paths. Then unpack the declared paths of the archive of `restore.yml` into the server."""
        for path in paths:
            shutil.rmtree(self.root / path, ignore_errors=True)
        declared = [path.lstrip("/") for path in values["vpsmith_archive_paths"]]
        if declared:
            archive = values["vpsmith_archive_local"]
            subprocess.run(["tar", "--zstd", "-C", self.root, "-xf", archive, *declared], check=True)


class _Finished:
    def __init__(self, returncode):
        self.returncode, self.pid, self.stdout = returncode, os.getpid(), io.StringIO("recorded\n")

    def wait(self, timeout=None):
        return self.returncode


class AcceptanceFlowTests(unittest.TestCase):
    def setUp(self):
        tools = {name: shutil.which(name) for name in ("age", "age-keygen", "git", "tar", "zstd")}
        missing = sorted(name for name, path in tools.items() if path is None)
        if missing:
            self.fail(f"acceptance test requires: {', '.join(missing)}")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "data"
        self.manager = ContainerStore(self.data_dir)

    def assert_import_reproduces_project(self, tag, release_commit):
        """The exported project file gives the same project on a new station. Its repository accepts a new commit."""
        export = Path(self._tmp.name) / "acceptance.vpsmith.age"
        with self.manager.export_config_backup() as exported:
            export.write_bytes(exported.read())
        second = ContainerStore(Path(self._tmp.name) / "second")
        with self.assertRaises(ContainerError):
            second.import_config_backup(export, "wrong password entirely!!")
        self.assertEqual(second.import_config_backup(export, PASSWORD), "acceptance")
        restored = second.open("acceptance", PASSWORD)
        restored_state = load_state(restored.path)
        self.assertEqual(restored_state.source, GitSource(kind="local"))
        self.assertEqual(restored_state.target.core.release_tag, tag)
        self.assertTrue((restored.path / "repo" / "packages" / "core-acceptance" / "module.yaml").is_file())
        restored_repo = restored.path / "repo"
        self.assertTrue((restored_repo / ".git").is_dir())
        self.assertEqual(git(restored_repo, "remote"), "")
        self.assertEqual(git(restored_repo, "rev-parse", tag), release_commit)
        self.assertFalse(any(restored.backups.iterdir()))
        (restored_repo / "post-import.txt").write_text("works\n", encoding="utf-8")
        commit = commit_changes(GitRepo(restored_repo, None), "Post-import commit\n", push=False)
        self.assertEqual(git(restored_repo, "rev-parse", "HEAD"), commit)

    def released_core_project(self):
        """Make a project in Local Git mode with a released Core and its Cloud-init.

        Give the project, its repository, the tag and the Core.
        """
        opened = self.manager.create("rebuild", PASSWORD)
        project = Workspace(opened.path, opened.backups)
        repo = initialize_repository(opened.path)
        project.save(replace(project.state, source=GitSource(kind="local")))
        write_core_package(repo)
        commit_changes(GitRepo(repo, None), "Add core\n", push=False)
        _package, tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-acceptance")
        core = project.release("core-acceptance", "1.0.0", tag)
        project.configure_cloud_init(core, AnsibleTarget("203.0.113.30", "vpsmith", 22), {"domain": "a.test"})
        return project, repo, tag, core

    def test_full_project_release_and_apply_flow(self):
        # 1. Project container lifecycle.
        opened = self.manager.create("acceptance", PASSWORD)
        ensure_local_age_identity(opened.path)
        self.assertTrue((self.data_dir / "projects" / "acceptance.vpsmith.age").is_file())

        # 2. Local project repository as source of truth.
        repo = initialize_repository(opened.path)
        save_state(opened.path, replace(load_state(opened.path), source=GitSource(kind="local")))
        write_core_package(repo)
        self.assertTrue((repo / "packages" / "core-acceptance" / "module.yaml").is_file())

        # 3. Release only from committed working state, apply only from the tag.
        package, tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-acceptance")
        self.assertEqual(tag, "vpsmith/core-acceptance/1.0.0")
        self.assertEqual(
            list_releases(ReleaseSource(GitRepo(repo, None), remote=False), "core-acceptance"),
            (("1.0.0", tag),),
        )
        release = materialize_release(
            opened.path, GitRepo(repo, None), ReleaseRef("core-acceptance", "1.0.0", tag), authority="local"
        )
        self.assertEqual(release.release_commit, package.release_commit)

        # 4. Bootstrap gate and Cloud-init binding are enforced.
        save_state(
            opened.path,
            State(
                project_name="acceptance",
                source=GitSource(kind="local"),
                target=TargetState(
                    host="203.0.113.20",
                    port=22,
                    user="vpsmith",
                    desired_core=PackageRef("core-acceptance", "1.0.0", tag),
                ),
            ),
        )
        target = AnsibleTarget("203.0.113.20", "vpsmith", 22)
        with self.assertRaisesRegex(RunnerError, "bootstrap check"):
            run_operation(OperationContext(opened.path, target), release, "apply")
        bare = replace(release, release_tag=None)
        with self.assertRaisesRegex(RunnerError, "verified Git release"):
            run_operation(OperationContext(opened.path, target), bare, "apply")
        save_state(
            opened.path,
            replace(load_state(opened.path), target=replace(load_state(opened.path).target, bootstrap_complete=True)),
        )

        # 5. Apply from the released tag records the installed ref.
        def recorded_execute(argv, **kwargs):
            self.assertEqual(Path(argv[0]).name, "ansible-playbook")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        context = OperationContext(opened.path, target, execute=recorded_execute)
        result = run_operation(context, release, "apply", {"domain": "a.test"})
        self.assertEqual(result.status, "success")
        state = load_state(opened.path)
        self.assertEqual(state.target.core, PackageRef("core-acceptance", "1.0.0", tag, {"domain": "a.test"}))

        # 6. Internal persistent-path snapshot with Replace-Semantik available.
        # The no-persistent-path core exercises the real tar/zstd/age snapshot
        # path; the SSH-driven automation step needs a live target (VM stage).
        write_min_core_package(repo)
        commit_changes(GitRepo(repo, None), "Add minimal core\n", push=False)
        min_release, _min_tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-min")
        min_release = materialize_release(
            opened.path, GitRepo(repo, None), ReleaseRef("core-min", min_release.version, _min_tag), authority="local"
        )
        tools = BackupTools(operation_runner=recorded_operation_runner)
        manager = BackupManager(opened.path, target, backups=opened.backups, tools=tools)
        snapshot = manager.create(min_release)
        self.assertTrue(snapshot.is_file())
        self.assertEqual(snapshot.parent, opened.backups / "internal")
        self.assertFalse(snapshot.is_relative_to(opened.path))

        # 7. Project file export/import reproduces the project on a fresh station.
        self.assert_import_reproduces_project(tag, release.release_commit)

    def test_a_lost_vps_is_rebuilt_in_the_same_project_with_its_data(self):
        project, repo, tag, core = self.released_core_project()
        lines = []
        first = RecordedServer(Path(self._tmp.name) / "first-vps")

        # 1. Install on the first server, keep data there and save it.
        with first:
            self.assertEqual(workflows.check_bootstrap(project, lines.append).status, "success")
            project.reload()
            workflows.check_apply(project, core)
            self.assertEqual(apply_core(project, core, lines.append).status, "success")
            project.reload()  # Studio reads the state anew per request
            data = first.root / "srv/vpsmith/core-acceptance/state.txt"
            data.write_text("precious\n", encoding="utf-8")
            outcome = workflows.snapshot_all(project, lines.append)
            self.assertEqual(outcome.status, "success", outcome.error)

        # 2. An update takes the mandatory safety point first; its restore brings the old data back.
        (repo / "packages/core-acceptance/ansible/apply.yml").write_text("---\n- name: changed\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "Change core\n", push=False)
        _update, update_tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-acceptance")
        update = project.release("core-acceptance", "1.0.1", update_tag)
        with first:
            self.assertEqual(apply_core(project, update, lines.append).snapshot, True)
            data.write_text("damaged by the update\n", encoding="utf-8")
            backups = project.backups(lines.append)
            causes = {entry.info.cause: entry for entry in backups.snapshots()}  # within one second: no order
            self.assertEqual(sorted(causes), ["manual", "update"])
            before_update = causes["update"]
            self.assertEqual(before_update.info.package_version, "1.0.0")
            restore_snapshot(backups, before_update.name, save_current=True)
            # The restore saved the damaged state first; a rebuild must still bring the restored data back.
            saved = [entry for entry in backups.snapshots() if entry.info.package_version == "1.0.1"]
            self.assertEqual([entry.info.cause for entry in saved], ["manual"])
        self.assertEqual(data.read_text(encoding="utf-8"), "precious\n")
        self.assertEqual(project.reload().target.core.version, "1.0.0")  # the restore applied the old release

        # 3. The first server is lost: point the project at a new one and rebuild it with the data.
        time.sleep(1)  # safety points record whole seconds; a new server never comes up within the same one
        project.retarget(AnsibleTarget("203.0.113.31", "vpsmith", 22))
        state = project.reload()
        self.assertEqual((state.target.host, state.target.bootstrap_complete), ("203.0.113.31", False))
        self.assertIn("#cloud-config", project.cloud_init)
        second = RecordedServer(Path(self._tmp.name) / "second-vps")
        with second:
            self.assertEqual(workflows.check_bootstrap(project, lines.append).status, "success")
            state = project.reload()
            snapshots = project.backups().snapshots()
            self.assertEqual(
                [item.id for item in rebuild(state, read_history(project.path), snapshots).apply], ["core-acceptance"]
            )
            facts = OverviewFacts(state, GitSummary("clean"), read_history(project.path), {}, True, snapshots)
            self.assertEqual(next_action(facts).kind, "rebuild_apply")
            with self.assertRaisesRegex(WorkspaceError, "Neuaufbau"):
                workflows.check_snapshot(project, "core-acceptance")
            with self.assertRaisesRegex(WorkspaceError, "installierte Version 1.0.0"):
                workflows.check_apply(project, update)
            installed = project.release("core-acceptance", "1.0.0", tag)
            workflows.check_apply(project, installed)
            self.assertEqual(apply_core(project, installed, lines.append).status, "success")
            moved = second.root / "srv/vpsmith/core-acceptance/state.txt"
            self.assertEqual(moved.read_text(encoding="utf-8"), "fresh\n")
            [pending] = rebuild(project.reload(), read_history(project.path), project.backups().snapshots()).restore
            restore_snapshot(project.backups(lines.append), pending.name)
        self.assertEqual(moved.read_text(encoding="utf-8"), "precious\n")
        history, snapshots = read_history(project.path), project.backups().snapshots()
        self.assertFalse(rebuild(project.reload(), history, snapshots))
        facts = OverviewFacts(project.state, GitSummary("clean"), history, {}, True, snapshots)
        self.assertEqual(next_action(facts).kind, "all_clear")
        self.assertNotIn("backup.yml", second.playbooks)  # no safety point of the empty new server was taken

    def test_app_export_and_secret_recovery_require_package_contract(self):
        opened = self.manager.create("contractless", PASSWORD)
        release_dir = opened.path / "releases" / "core-acceptance" / "1.0.0"
        (release_dir / "ansible").mkdir(parents=True)
        manifest = dict(CORE_MANIFEST)
        (release_dir / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        for name in ("apply.yml", "validate.yml"):
            (release_dir / "ansible" / name).write_text("---\n- name: noop\n", encoding="utf-8")
        (release_dir / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")
        package = replace(
            load_package(release_dir), release_tag="vpsmith/core-acceptance/1.0.0", release_commit="a" * 40
        )
        manager = BackupManager(opened.path, AnsibleTarget("203.0.113.21", "vpsmith", 22), backups=opened.backups)
        with self.assertRaisesRegex(BackupError, "does not implement an app export"):
            manager.create_module_backup(package)
        with self.assertRaisesRegex(BackupError, "secrets recovery"):
            manager.export_secrets(package)


if __name__ == "__main__":
    unittest.main()
