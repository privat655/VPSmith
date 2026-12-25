import io
import json
import os
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml
from support import STUB_PLAYBOOK, Absent, StudioTestBase, ansible_vars, local_release, plan_token

from vpsmith.platform.gitsync import GitRepo, initialize_repository
from vpsmith.platform.lifecycle import ApplicationLifecycle
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.releases import ReleaseSource, create_release
from vpsmith.platform.secrets import delete_secret_values, ensure_secret_values, load_optional_secrets
from vpsmith.platform.state import load_state, save_state

DECLARED_SECRETS = {
    "core-test": ["core_shared"],
    "app-keep": ["app_shared"],
    "app-remove": ["core_shared", "app_shared", "exclusive"],
}
UNREACHABLE = 'fatal: [managed]: UNREACHABLE! => {"msg": "Host key verification failed."}\n'


class RemoveIntegrityTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("remove", password="synthetic password")
        self.project = self.app.config["VPSMITH_CONTAINERS"].current.path
        repo = initialize_repository(self.project)
        refs = [self.release(repo, identifier, secret_ids) for identifier, secret_ids in DECLARED_SECRETS.items()]
        target = TargetState(host="203.0.113.1", bootstrap_complete=True, core=refs[0], apps=tuple(refs[1:]))
        save_state(self.project, State(project_name="remove", source=GitSource("local"), target=target))
        self.values = {identifier: f"value-{identifier}" for identifier in DECLARED_SECRETS["app-remove"]}
        ensure_secret_values(self.project, self.values, ())
        self.executed = []
        self.fail_purge = self.fail_backup = False
        self.fail_validation = False
        self.raise_validation = False
        self.enterContext(mock.patch("subprocess.Popen", side_effect=partial(self.execute, subprocess.Popen)))

    def release(self, repo, identifier, secret_ids):
        """Write the package with the user secrets and stub playbooks. Release it. Give its reference."""
        core = identifier == "core-test"
        root = repo / "packages" / identifier
        (root / "ansible").mkdir(parents=True)
        manifest = dict(
            schema=1,
            id=identifier,
            kind="core" if core else "app",
            version="1.0.0",
            display_name=identifier,
            inputs=[],
            persistent_paths=[] if core else [f"/srv/{identifier}/data"],
            secrets=[dict(id=value, source="user") for value in secret_ids],
        )
        manifest.update(
            dict(platform=dict(os="test", release="1", arch="test")) if core else dict(core="core-test", requires=[])
        )
        (root / "module.yaml").write_text(yaml.safe_dump(manifest))
        if core:
            (root / "cloud-init.yaml.j2").write_text("#cloud-config\n")
        for operation in ("apply", "validate", "remove"):
            (root / f"ansible/{operation}.yml").write_text(STUB_PLAYBOOK)
        package = local_release(self.project, repo, identifier)
        return PackageRef(identifier, package.version, package.release_tag)

    def execute(self, popen, argv, **kwargs):
        """The fake `Popen`. It starts no `ansible-playbook` command. It records each of these commands that it accepts.

        Other commands go to `popen`.
        """
        if argv[0] != "ansible-playbook":
            return popen(argv, **kwargs)
        values, name = ansible_vars(argv), Path(argv[-1]).name
        if self.raise_validation and name == "validate.yml":
            raise FileNotFoundError(2, "No such file or directory", "synthetic-tool")
        self.executed.append((name, values))
        code, output = self.playbook_result(name)
        if name == "backup.yml" and not code:  # the fetched archive of the safety point, here empty
            empty = ["tar", "--zstd", "-cf", values["vpsmith_archive_local"], "--files-from", "/dev/null"]
            subprocess.run(empty, check=True)
        return SimpleNamespace(stdout=io.StringIO(output), wait=lambda: code)

    def playbook_result(self, name):
        """The exit code and the output that the fake gives for the playbook with this name."""
        if self.fail_validation and name == "validate.yml":
            return 4, UNREACHABLE
        failing = (self.fail_purge and name == "delete_paths.yml") or (self.fail_backup and name == "backup.yml")
        return (2 if failing else 0), "synthetic operation\n"

    def remove(self, expected_status, *parts):
        """Plan the removal of `app-remove`. Send the confirmation. The stream has the status and each part."""
        response = self.post("/target/app-remove/plan/remove", _csrf=self.csrf())
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        events = self.events(self.confirm_removal(plan_token(response.text)))
        self.assert_contains(events, f'"status": "{expected_status}"', *parts)

    def confirm_removal(self, token, confirmation="REMOVE app-remove"):
        """Send the confirmation text for the signed removal plan of the token. Give the response."""
        return self.post("/target/confirm", plan_token=token, destructive_confirmation=confirmation, _csrf=self.csrf())

    def confirm(self, token):
        """Send the confirmation for the signed plan of the token. Give the response."""
        return self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())

    def result_page(self, response):
        """The result page of the operation that the response started."""
        return self.client.get(response.headers["Location"] + "/result").get_data(as_text=True)

    def safety_points(self):
        return sorted((self.app.config["VPSMITH_CONTAINERS"].current.backups / "internal").glob("*.tar.age"))

    def playbooks(self):
        """The names of the recorded playbooks, in their sequence."""
        return [name for name, _ in self.executed]

    def test_mistyped_confirmation_renders_the_plan_again_without_removing(self):
        response = self.post("/target/app-remove/plan/remove", _csrf=self.csrf())
        typo = self.confirm_removal(plan_token(response.text), "remove app-remove")
        self.assert_response(typo, 400, "Gib exakt REMOVE app-remove ein.", 'aria-invalid="true"')
        self.assertEqual(self.executed, [])
        self.assert_retained()
        confirmed = self.confirm_removal(plan_token(typo.text))
        self.assertIn('"status": "success"', self.events(confirmed))

    def assert_retained(self):
        self.assertIn("app-remove", [ref.id for ref in load_state(self.project).target.apps])
        self.assertEqual(load_optional_secrets(self.project, self.values), self.values)

    def test_remove_keeps_secrets_shared_with_installed_packages(self):
        self.remove("success")
        self.assertEqual(load_optional_secrets(self.project, self.values), self.values)
        self.assertEqual([ref.id for ref in load_state(self.project).target.apps], ["app-keep"])
        self.assertEqual(self.playbooks(), ["backup.yml", "remove.yml", "delete_paths.yml"])
        self.assertEqual(self.executed[-1][1]["vpsmith_persistent_paths"], ["/srv/app-remove/data"])

    def test_remove_saves_the_data_first_and_keeps_the_secrets_needed_to_restore_it(self):
        page = self.post("/target/app-remove/plan/remove", _csrf=self.csrf()).get_data(as_text=True)
        self.assert_contains(
            page,
            "Sicherheitspunkt (interner Snapshot) des aktuellen Stands erstellen",
            "für die Wiederherstellung im verschlüsselten Projekt",
            Absent("und die Secrets exclusive."),
            "Version 1.0.0 neu installieren und den Sicherheitspunkt von vor dem Entfernen",
        )
        self.remove("success")
        self.assertEqual(self.executed[0][1]["vpsmith_persistent_paths"], ["/srv/app-remove/data"])  # backup.yml
        self.assertEqual(len(self.safety_points()), 1)
        backups = self.client.get("/project-backups").get_data(as_text=True)
        self.assertIn("Package nicht installiert", backups)  # restorable once the same version is installed again
        self.assert_contains(backups, 'action="/target/app-remove/plan/apply"', "Version 1.0.0 neu installieren")

    def update_removed_package(self, *, data=True):
        """Install a release with required inputs and a generated secret; keep a newer release available."""
        repo = self.project / "repo"
        manifest = repo / "packages/app-remove/module.yaml"
        raw = yaml.safe_load(manifest.read_text())
        raw["inputs"] = [dict(id="hostname", type="string", required=True)]
        raw["secrets"][-1]["source"] = "generated"
        if not data:
            raw["persistent_paths"] = []
        manifest.write_text(yaml.safe_dump(raw))
        package = local_release(self.project, repo, "app-remove")
        state = load_state(self.project)
        installed = PackageRef.with_inputs(
            package.id, package.version, package.release_tag, {"hostname": "app.example.com"}
        )
        apps = tuple(installed if ref.id == package.id else ref for ref in state.target.apps)
        save_state(self.project, replace(state, target=replace(state.target, apps=apps)))
        raw["version"] = "2.0.0"
        manifest.write_text(yaml.safe_dump(raw))
        create_release(ReleaseSource(GitRepo(repo, None), remote=False), package.id)
        return package

    def confirm_apply(self, plan):
        self.assertEqual(plan.status_code, 200, plan.get_data(as_text=True))
        response = self.confirm(plan_token(plan.text))
        self.assertIn('"status": "success"', self.events(response))

    def test_remove_reinstall_and_restore_keep_the_version_inputs_and_original_generated_secret(self):
        package = self.update_removed_package()
        self.remove("success")
        [snapshot] = self.safety_points()
        plan = self.post("/target/app-remove/plan/apply", snapshot=snapshot.name, _csrf=self.csrf())
        self.assertIn(f"Version {package.version}", plan.get_data(as_text=True))
        self.confirm_apply(plan)
        ref = next(ref for ref in load_state(self.project).target.apps if ref.id == package.id)
        self.assertEqual((ref.version, ref.input_values), (package.version, {"hostname": "app.example.com"}))
        plan = self.post("/internal-snapshots/restore/plan", snapshot=snapshot.name, _csrf=self.csrf())
        token = plan_token(plan.text)
        response = self.post(
            "/internal-snapshots/restore/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf()
        )
        self.assertIn('"status": "success"', self.events(response))
        applied = [values for name, values in self.executed if name == "apply.yml"]
        self.assertEqual([values["exclusive"] for values in applied], [self.values["exclusive"]] * 2)

    def test_the_apply_plan_says_whether_a_generated_secret_is_stored_or_created(self):
        self.update_removed_package()  # "exclusive" is a generated secret with a stored value
        repo = self.project / "repo"
        manifest = repo / "packages/app-remove/module.yaml"
        raw = yaml.safe_load(manifest.read_text())
        raw.update(version="3.0.0", secrets=[*raw["secrets"], dict(id="fresh_key", source="generated")])
        manifest.write_text(yaml.safe_dump(raw))
        package, _tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "app-remove")
        plan = self.post(
            "/target/app-remove/plan/apply",
            version=package.version,
            input_hostname="app.example.com",
            _csrf=self.csrf(),
        )
        page = plan.get_data(as_text=True)
        self.assertEqual(plan.status_code, 200, page)
        self.assertIn("exclusive: <strong>vom Package verwaltet; gespeichert</strong>", page)
        self.assertIn("fresh_key: <strong>vom Package verwaltet; wird mit der Bestätigung erzeugt</strong>", page)

    def test_reinstallation_from_a_safety_point_blocks_missing_secrets_before_execution(self):
        self.update_removed_package()
        self.remove("success")
        [snapshot] = self.safety_points()
        delete_secret_values(self.project, ["exclusive"])
        self.executed.clear()
        response = self.post("/target/app-remove/plan/apply", snapshot=snapshot.name, _csrf=self.csrf())
        self.assert_response(response, 400, "ursprünglichen Secrets")
        self.assertEqual(self.executed, [])
        self.assertEqual(load_optional_secrets(self.project, ["exclusive"]), {})

    def test_a_reinstallation_plan_is_bound_to_its_snapshot_and_secrets(self):
        self.update_removed_package()
        self.remove("success")
        [snapshot] = self.safety_points()
        plan = self.post("/target/app-remove/plan/apply", snapshot=snapshot.name, _csrf=self.csrf())
        self.assertEqual(plan.status_code, 200)
        token = plan_token(plan.text)
        ensure_secret_values(self.project, {"exclusive": "changed-after-plan"}, ())
        self.executed.clear()
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assertEqual(self.executed, [])

    def test_a_reinstallation_uses_local_release_authority_even_in_github_mode(self):
        from vpsmith.platform import gitsync

        self.update_removed_package()
        self.remove("success")
        [snapshot] = self.safety_points()
        state = load_state(self.project)
        save_state(self.project, replace(state, source=GitSource("github", "example", "repo")))
        ensure_secret_values(self.project, {"__vpsmith_github_pat": "synthetic-token"}, ())
        original = gitsync._git

        def offline(repo, arguments, *args, **kwargs):
            self.assertNotIn(arguments[0], {"fetch", "ls-remote", "push", "pull"})
            return original(repo, arguments, *args, **kwargs)

        with mock.patch.object(gitsync, "_git", side_effect=offline):
            self.confirm_apply(self.post("/target/app-remove/plan/apply", snapshot=snapshot.name, _csrf=self.csrf()))

    def test_a_reinstallation_rejects_a_foreign_package_or_a_deleted_snapshot(self):
        self.update_removed_package()
        self.remove("success")
        [snapshot] = self.safety_points()
        self.executed.clear()
        foreign = self.post("/target/app-keep/plan/apply", snapshot=snapshot.name, _csrf=self.csrf())
        self.assertEqual(foreign.status_code, 400)
        plan = self.post("/target/app-remove/plan/apply", snapshot=snapshot.name, _csrf=self.csrf())
        token = plan_token(plan.text)
        deleted = self.post(
            "/project-backups/delete-snapshot", snapshot=snapshot.name, confirmed="yes", _csrf=self.csrf()
        )
        self.assertEqual(deleted.status_code, 302)
        self.assertEqual(self.confirm(token).status_code, 400)
        self.assertEqual(self.executed, [])

    def test_removing_an_app_without_data_still_deletes_only_its_exclusive_secrets(self):
        self.update_removed_package(data=False)
        self.remove("success")
        self.assertEqual(
            load_optional_secrets(self.project, self.values),
            {key: value for key, value in self.values.items() if key != "exclusive"},
        )

    def test_a_failed_safety_point_removes_nothing(self):
        self.fail_backup = True
        self.remove("failed", "Sicherheitspunkt des aktuellen Stands fehlgeschlagen, nichts wurde entfernt")
        self.assertEqual(self.playbooks(), ["backup.yml"])
        self.assert_retained()
        self.assertEqual(self.safety_points(), [])

    def test_a_rebuilt_target_without_the_apps_data_removes_it_without_safety_point(self):
        from vpsmith.platform.history import HistoryEntry, append_history

        for number, (operation, package_id) in enumerate((("bootstrap", "core-test"), ("apply", "core-test"))):
            operation_id = f"{number:032x}"
            entry = HistoryEntry(operation_id, operation, package_id, "1.0.0", "success", 0, f"logs/{operation_id}.log")
            append_history(self.project, entry)
        page = self.post("/target/app-remove/plan/remove", _csrf=self.csrf()).get_data(as_text=True)
        self.assertNotIn("Sicherheitspunkt (interner Snapshot)", page)
        self.remove("success")
        self.assertEqual(self.playbooks(), ["remove.yml", "delete_paths.yml"])

    def test_failed_purge_keeps_retry_state_and_secrets(self):
        self.fail_purge = True
        self.remove("failed")
        self.assert_retained()
        entries = [json.loads(line) for line in (self.project / "history/operations.jsonl").read_text().splitlines()]
        self.assertEqual(
            (entries[-1]["operation"], entries[-1]["status"], entries[-1]["exit_code"]), ("remove", "failed", 2)
        )
        registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]
        operation = next(iter(registry._operations.values()))
        self.assert_page(
            f"/operations/{operation.id}/result",
            f"/logs/{operation.id}",
            "Exit-Code 2",
            "app-remove bleibt installiert.",
            "Seine Daten liegen als Sicherheitspunkt",
        )
        self.assertIn("synthetic operation", self.client.get(f"/logs/{operation.id}").get_data(as_text=True))
        self.fail_purge = False
        self.remove("success")

    def test_partial_apply_and_snapshot_still_diagnose_a_connection_failure(self):
        self.fail_validation = True
        for path in ("/target/app-remove/plan/apply", "/internal-snapshots/app-remove"):
            with self.subTest(path=path):
                response = self.post(path, version="1.0.0", _csrf=self.csrf())
                if "plan" in path:
                    response = self.confirm(plan_token(response.text))
                self.events(response)
                self.assert_contains(
                    self.result_page(response),
                    "Teilweise:",
                    "Host-Key geändert",
                    'action="/target/host-key-reset/plan"',
                    Absent("Prüfung wiederholen"),
                )

    def test_an_exception_after_the_update_safety_point_preserves_it_on_the_result(self):
        self.update_removed_package()
        planned = self.post("/target/app-remove/plan/apply", version="2.0.0", _csrf=self.csrf())
        token = plan_token(planned.text)
        real_run = ApplicationLifecycle.run

        def fail_apply(lifecycle, package, operation, **kwargs):
            if operation == "apply":
                raise FileNotFoundError(2, "No such file or directory", "synthetic-tool")
            return real_run(lifecycle, package, operation, **kwargs)

        with (
            mock.patch("vpsmith.platform.lifecycle.ApplicationLifecycle.run", new=fail_apply),
            self.assertLogs(self.app.logger, "ERROR"),
        ):
            response = self.confirm(token)
            self.events(response)
        page = self.result_page(response)
        self.assertEqual(len(self.safety_points()), 1)
        self.assertIn("Sicherheitspunkt von vor dem Update", page)
        self.assertIn("synthetic-tool", page)

    def test_an_exception_in_validation_keeps_the_successfully_applied_state_partial(self):
        self.raise_validation = True
        plan = self.post("/target/app-remove/plan/apply", version="1.0.0", _csrf=self.csrf())
        token = plan_token(plan.text)
        with self.assertLogs(self.app.logger, "ERROR"):
            response = self.confirm(token)
            self.events(response)
        page = self.result_page(response)
        self.assertIn("Teilweise: angewendet, Prüfung fehlgeschlagen", page)
        self.assertIn("Prüfung wiederholen", page)
        self.assertIn("synthetic-tool", page)

    def test_post_replace_sync_failure_restores_state_and_secrets_for_retry(self):
        from vpsmith.platform import files

        real_sync, replaced = files.sync_directory, []
        real_replace = os.replace

        def track_replace(source, destination):
            real_replace(source, destination)
            replaced.append(Path(destination).name)

        def fail_after_state_replace(path):
            if replaced and replaced[-1] == "state.json":
                raise OSError("synthetic sync failure after the state replacement")
            return real_sync(path)

        with (
            mock.patch("vpsmith.platform.files.os.replace", side_effect=track_replace),
            mock.patch("vpsmith.platform.files.sync_directory", side_effect=fail_after_state_replace),
        ):
            self.remove("failed")
        self.assert_retained()
        self.remove("success")

    def test_secret_or_state_write_failure_keeps_retry_material(self):
        self.update_removed_package(data=False)
        for filename in ("secrets.age", "state.json"):
            with self.subTest(filename=filename):
                with mock.patch("os.replace", side_effect=self.replace_except(filename)):
                    self.remove("failed")
                self.assert_retained()
        self.remove("success")

    def replace_except(self, filename):
        """A fake `os.replace` that does not replace the file of the project with this name."""
        real_replace = os.replace

        def fail_replace(source, destination):
            if Path(destination) == self.project / filename:
                raise OSError("synthetic persistence failure")
            return real_replace(source, destination)

        return fail_replace
