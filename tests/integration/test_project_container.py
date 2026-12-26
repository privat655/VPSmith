import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository
from vpsmith.platform.model import GitSource, State, TargetState
from vpsmith.platform.containers import ContainerError, ContainerStore
from vpsmith.platform.state import load_state, save_state


def required_tools():
    return {name: shutil.which(name) for name in ("age", "age-keygen", "git", "tar", "zstd")}


def git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ProjectContainerIntegrationTests(unittest.TestCase):
    def forged_b2(self, name: str) -> Path:
        """A B2 file built outside Studio's export checks, as foreign input would be."""
        project, password = self.manager._require_open()
        export = Path(self._tmp.name) / f"{name}-B2.vpsmith.age"
        self.manager._pack(project.path, password, export)
        return export

    def setUp(self):
        missing = sorted(name for name, path in required_tools().items() if path is None)
        if missing:
            self.fail(f"integration test requires: {', '.join(missing)}")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "data"
        self.manager = ContainerStore(self.data_dir)
        self.password = "correct horse battery staple"

    def test_create_persist_close_open_roundtrip_preserves_state(self):
        opened = self.manager.create("alpha", self.password)
        repo = initialize_repository(opened.path)
        (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        commit = commit_changes(GitRepo(repo, None), "Initial\n", push=False)
        git(repo, "tag", "vpsmith/test/1.0.0")
        save_state(
            opened.path,
            load_state(opened.path).__class__(
                project_name="alpha",
                source=GitSource(kind="local"),
                target=TargetState(host="203.0.113.9", port=2222, user="root"),
            ),
        )
        self.manager.close()

        self.assertTrue((self.data_dir / "projects" / "alpha.vpsmith.age").is_file())
        self.assertFalse((self.data_dir / "open" / "alpha").exists())
        self.assertEqual([item.name for item in self.manager.list_projects()], ["alpha"])

        reopened = self.manager.open("alpha", self.password)
        state = load_state(reopened.path)
        self.assertEqual(state.target.host, "203.0.113.9")
        self.assertEqual(state.target.port, 2222)
        self.assertEqual(state.source, GitSource(kind="local"))
        self.assertEqual(git(reopened.path / "repo", "rev-parse", "HEAD"), commit)
        self.assertEqual(git(reopened.path / "repo", "rev-parse", "vpsmith/test/1.0.0"), commit)
        self.assertEqual(git(reopened.path / "repo", "remote"), "")

    def test_open_with_wrong_password_is_rejected_and_leaves_no_workspace(self):
        self.manager.create("beta", self.password)
        self.manager.close()
        with self.assertRaises(ContainerError):
            self.manager.open("beta", "totally wrong password 123")
        self.assertFalse((self.data_dir / "open" / "beta").exists())

    def test_workspace_files_are_restricted_to_the_owner(self):
        opened = self.manager.create("gamma", self.password)
        for path in opened.path.rglob("*"):
            with self.subTest(path=path.name):
                self.assertLessEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_b2_export_excludes_vps_data_archives_and_import_restores_project(self):
        opened = self.manager.create("delta", self.password)
        repo = initialize_repository(opened.path)
        nested = repo / "packages" / "backups"
        nested.mkdir(parents=True)
        (nested / "module.txt").write_text("must survive\n", encoding="utf-8")
        commit = commit_changes(GitRepo(repo, None), "Tracked Git state\n", push=False)
        git(repo, "tag", "vpsmith/example/1.0.0")
        git(repo, "branch", "backups")
        save_state(opened.path, load_state(opened.path).__class__(project_name="delta", source=GitSource(kind="local")))
        (opened.backups / "internal").mkdir()
        (opened.backups / "internal" / "vps-data.tar.age").write_bytes(b"pretend vps data")
        (opened.path / "history").mkdir()
        (opened.path / "history" / "operations.jsonl").write_text("{}\n", encoding="utf-8")
        export = Path(self._tmp.name) / "delta-B2.vpsmith.age"
        with self.manager.export_config_backup() as exported:
            export.write_bytes(exported.read())
        self.assertTrue(export.is_file())

        second = ContainerStore(Path(self._tmp.name) / "second")
        with self.assertRaises(ContainerError):
            second.import_config_backup(export, "wrong password entirely!!")
        name = second.import_config_backup(export, self.password)
        self.assertEqual(name, "delta")
        self.assertEqual([item.name for item in second.list_projects()], ["delta"])
        restored = second.open("delta", self.password)
        self.assertTrue((restored.path / "history" / "operations.jsonl").is_file())
        self.assertEqual(list(restored.backups.iterdir()), [])
        self.assertTrue((opened.backups / "internal" / "vps-data.tar.age").is_file())
        restored_repo = restored.path / "repo"
        self.assertTrue((restored_repo / ".git").is_dir())
        self.assertTrue((restored_repo / "packages" / "backups" / "module.txt").is_file())
        self.assertEqual(git(restored_repo, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(restored_repo, "rev-parse", "backups"), commit)
        self.assertEqual(git(restored_repo, "rev-parse", "vpsmith/example/1.0.0"), commit)
        (restored_repo / "after-import.txt").write_text("ok\n", encoding="utf-8")
        self.assertTrue(commit_changes(GitRepo(restored_repo, None), "After import\n", push=False))

    def test_import_refuses_to_overwrite_existing_project(self):
        self.manager.create("epsilon", self.password)
        export = Path(self._tmp.name) / "epsilon-B2.vpsmith.age"
        with self.manager.export_config_backup() as exported:
            export.write_bytes(exported.read())
        with self.assertRaises(ContainerError):
            self.manager.import_config_backup(export, self.password)

    def test_failed_archive_preflight_preserves_workspace_and_previous_container(self):
        opened = self.manager.create("preflight", self.password)
        container = self.data_dir / "projects/preflight.vpsmith.age"
        previous = container.read_bytes()
        unsafe = opened.path / "unsafe"
        for kind in ("absolute-link", "escaping-link", "fifo"):
            with self.subTest(kind=kind):
                if kind == "fifo":
                    os.mkfifo(unsafe)
                else:
                    unsafe.symlink_to(opened.path / "state.json" if kind == "absolute-link" else "../../outside")
                try:
                    with self.assertRaisesRegex(
                        ContainerError, "unsafe link|outside the project|unsupported file type"
                    ):
                        self.manager.close()
                    self.assertEqual(self.manager.current, opened)
                    self.assertTrue(opened.path.is_dir())
                    self.assertEqual(container.read_bytes(), previous)
                finally:
                    unsafe.unlink()
        self.manager.close()
        self.assertEqual(self.manager.open("preflight", self.password).name, "preflight")

    def test_chained_relative_links_cannot_leave_the_workspace(self):
        import io
        import tarfile

        archive = Path(self._tmp.name) / "chain.tar"
        with tarfile.open(archive, "w") as opened:
            directory = tarfile.TarInfo("deep")
            directory.type = tarfile.DIRTYPE
            opened.addfile(directory)
            for name, target in (("deep/l", ".."), ("p", "deep/l/.."), ("q", "p/.."), ("history", "q/../outside")):
                link = tarfile.TarInfo(name)
                link.type, link.linkname = tarfile.SYMTYPE, target
                opened.addfile(link)
        workspace = Path(self._tmp.name) / "work"
        workspace.mkdir()
        subprocess.run(["tar", "-C", str(workspace), "-xf", str(archive)], check=True)
        with self.assertRaisesRegex(ContainerError, "outside the project"):
            ContainerStore._validate_extracted_links(workspace)
        with tarfile.open(archive, "a") as opened:
            payload = tarfile.TarInfo("deep/l/written.txt")
            payload.size = 1
            opened.addfile(payload, io.BytesIO(b"x"))
        with self.assertRaisesRegex(ContainerError, "below a link"):
            ContainerStore._validate_archive(archive)

    def test_import_rejects_git_hooks_and_command_configuration(self):
        for index, change in enumerate(("hook", "core.fsmonitor", "core.sshCommand", "alias.st")):
            with self.subTest(change=change):
                name = f"git{index}"
                opened = self.manager.create(name, self.password)
                repo = initialize_repository(opened.path)
                if change == "hook":
                    hook = repo / ".git" / "hooks" / "post-checkout"
                    hook.write_text("#!/bin/sh\n", encoding="utf-8")
                else:
                    git(repo, "config", change, "true")
                with self.assertRaisesRegex(ContainerError, "Export of the project file blocked"):
                    self.manager.export_config_backup()
                export = self.forged_b2(name)
                self.manager.close()
                second = ContainerStore(Path(self._tmp.name) / f"import{index}")
                with self.assertRaisesRegex(ContainerError, "hooks|not allowed"):
                    second.import_config_backup(export, self.password)
                self.assertEqual(second.list_projects(), ())

    def test_import_rejects_git_layout_that_redirects_configuration(self):
        """commondir/alternates/worktrees/nested repos move config, hooks and objects outside .git/config."""
        opened = self.manager.create("layout", self.password)
        repo = initialize_repository(opened.path)
        (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "Initial\n", push=False)
        marker = Path(self._tmp.name) / "marker"
        common = opened.path / "cache"
        shutil.copytree(repo / ".git", common)
        with (common / "config").open("a", encoding="utf-8") as handle:
            handle.write(f'[diff "probe"]\n\ttextconv = "touch {marker}; cat"\n')
        (repo / ".git" / "commondir").write_text("../../cache\n", encoding="utf-8")
        with self.assertRaisesRegex(ContainerError, "Export of the project file blocked"):
            self.manager.export_config_backup()
        export = self.forged_b2("layout")
        self.manager.close()
        second = ContainerStore(Path(self._tmp.name) / "import-layout")
        with self.assertRaisesRegex(ContainerError, "layout is not allowed: .git/commondir"):
            second.import_config_backup(export, self.password)
        self.assertEqual(second.list_projects(), ())
        self.assertFalse(marker.exists())

        def workspace_with(change):
            workspace = Path(tempfile.mkdtemp(dir=self._tmp.name))
            initialize_repository(workspace)
            change(workspace / "repo")
            return workspace

        changes = {
            "alternates": lambda r: (r / ".git/objects/info/alternates").write_text("/elsewhere\n"),
            "attributes": lambda r: (r / ".git/info/attributes").write_text("* diff=probe\n"),
            "worktrees": lambda r: (r / ".git/worktrees/x").mkdir(parents=True),
            "config.worktree": lambda r: (r / ".git/config.worktree").write_text("[core]\n"),
            "nested": lambda r: (r / "packages/p").mkdir(parents=True)
            or (r / "packages/p/.git").write_text("gitdir: /x\n"),
        }
        for name, change in changes.items():
            with self.subTest(change=name), self.assertRaisesRegex(ContainerError, "not allowed|nested"):
                second._validate_imported_repository(workspace_with(change), State(project_name="layout"))
        # Layouts produced by normal Studio use (release worktrees, gc, commit-graph) stay importable.
        normal = workspace_with(lambda r: None)
        repo = normal / "repo"
        (repo / "f.txt").write_text("x\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "One\n", push=False)
        git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(normal / "w"), "HEAD")
        git(repo, "worktree", "remove", "--force", str(normal / "w"))
        git(repo, "gc", "-q")
        git(repo, "commit-graph", "write", "--reachable")
        second._validate_imported_repository(normal, State(project_name="layout", source=GitSource(kind="local")))

    def test_second_studio_process_cannot_discard_an_open_workspace(self):
        opened = self.manager.create("locked", self.password)
        (opened.path / "unsaved.txt").write_text("change after last persist\n", encoding="utf-8")
        code = (
            "import sys; from vpsmith.platform.containers import ContainerStore, ContainerError\n"
            "try: ContainerStore(sys.argv[1])\nexcept ContainerError as exc: print(exc); sys.exit(3)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
        second = subprocess.run(
            [sys.executable, "-c", code, str(self.data_dir)], capture_output=True, text=True, env=env
        )
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertIn("already using", second.stdout)
        self.assertTrue((opened.path / "unsaved.txt").is_file())
        self.manager.close()
        self.assertTrue((self.data_dir / "projects" / "locked.vpsmith.age").is_file())

    def test_import_rejects_saved_inputs_that_would_set_ansible_variables(self):
        """Saved inputs reach ansible-playbook as extra-vars; a B2 file must not smuggle connection settings."""
        import json

        opened = self.manager.create("inputs", self.password)
        state_file = opened.path / "state.json"
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        ref = {"id": "core", "version": "1.0.0", "release_tag": "vpsmith/core/1.0.0"}
        ref["inputs"] = {"ansible_ssh_common_args": "-o ProxyCommand=false"}
        raw["target"] = {"host": "192.0.2.1", "user": "vpsmith", "port": 22, "bootstrap_complete": True, "core": ref}
        state_file.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ContainerError, "Export of the project file blocked"):
            self.manager.export_config_backup()
        export = self.forged_b2("inputs")
        second = ContainerStore(Path(self._tmp.name) / "import-inputs")
        with self.assertRaisesRegex(ContainerError, "project state"):
            second.import_config_backup(export, self.password)
        self.assertEqual(second.list_projects(), ())

    def test_import_rejects_template_or_zone_id_target_host(self):
        """The host becomes an Ansible connection value; an imported B2 state must not carry expressions."""
        import json

        for index, host in enumerate(("fe80::1%{{ lookup('pipe', 'id') }}", "fe80::1%eth0")):
            with self.subTest(host=host):
                name = f"host{index}"
                opened = self.manager.create(name, self.password)
                state_file = opened.path / "state.json"
                raw = json.loads(state_file.read_text(encoding="utf-8"))
                raw["target"] = {"host": host, "user": "vpsmith", "port": 22, "bootstrap_complete": False}
                state_file.write_text(json.dumps(raw), encoding="utf-8")
                export = self.forged_b2(name)
                self.manager.discard_current(name)
                second = ContainerStore(Path(self._tmp.name) / f"import-{name}")
                with self.assertRaisesRegex(ContainerError, "project state"):
                    second.import_config_backup(export, self.password)
                self.assertEqual(second.list_projects(), ())

    def test_b2_export_after_interrupted_release_stays_importable(self):
        """A release killed between worktree add and remove leaves .git/worktrees; B2 must still import."""
        opened = self.manager.create("interrupted", self.password)
        save_state(opened.path, State(project_name="interrupted", source=GitSource(kind="local")))
        repo = initialize_repository(opened.path)
        (repo / "f.txt").write_text("x\n", encoding="utf-8")
        commit_changes(GitRepo(repo, None), "One\n", push=False)
        leftover = opened.path / "vpsmith-release-worktree-abc" / "repo"
        git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(leftover), "HEAD")
        self.assertTrue((repo / ".git" / "worktrees").is_dir())
        with self.manager.export_config_backup() as exported:
            export = Path(self._tmp.name) / "interrupted-B2.vpsmith.age"
            export.write_bytes(exported.read())
        self.assertFalse((repo / ".git" / "worktrees").exists())
        self.assertFalse(leftover.parent.exists())
        self.manager.close()
        second = ContainerStore(Path(self._tmp.name) / "import-interrupted")
        self.assertEqual(second.import_config_backup(export, self.password), "interrupted")

    def test_password_control_characters_are_rejected_before_execution(self):
        from unittest.mock import Mock

        execute = Mock(side_effect=AssertionError("must not invoke a tool"))
        manager = ContainerStore(self.data_dir / "passwords", execute=execute)
        for code in (*range(32), *range(127, 160)):
            with self.subTest(code=code), self.assertRaisesRegex(ContainerError, "control characters"):
                manager.create("password", self.password + chr(code))
        execute.assert_not_called()

    def test_supported_password_is_preserved_exactly(self):
        password = "  quotes '\" and \\ symbols \u00e4\u03bb  "
        self.manager.create("exact", password)
        self.manager.close()
        with self.assertRaises(ContainerError):
            self.manager.open("exact", password.strip())
        self.assertEqual(self.manager.open("exact", password).name, "exact")


if __name__ == "__main__":
    unittest.main()
