import io
import json
import re
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import yaml
from support import Absent, StudioTestBase, ansible_vars

from vpsmith.platform.gitsync import GitRepo, initialize_repository
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.releases import ReleaseRef, ReleaseSource, create_release, materialize_release
from vpsmith.platform.secrets import load_secrets, merge_secret_values
from vpsmith.platform.state import load_state, save_state


class PlanIntegrityTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.post(
            "/projects/new",
            name="plans",
            password="synthetic password",
            password_confirm="synthetic password",
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.project = self.app.config["VPSMITH_CONTAINERS"].current.path
        self.repo = initialize_repository(self.project)
        root = self.repo / "packages/core-test"
        (root / "ansible").mkdir(parents=True)
        manifest = dict(
            schema=1,
            id="core-test",
            kind="core",
            version="1.0.0",
            display_name="Synthetic Core",
            platform=dict(os="test", release="1", arch="test"),
            inputs=[dict(id="setting", type="string", default="old")],
            secrets=[dict(id="access_key", source="user")],
            persistent_paths=[],
        )
        (root / "module.yaml").write_text(yaml.safe_dump(manifest))
        (root / "cloud-init.yaml.j2").write_text("#cloud-config\n")
        for operation in ("apply", "validate"):
            (root / f"ansible/{operation}.yml").write_text("- hosts: managed\n  gather_facts: false\n  tasks: []\n")
        package, tag = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        materialize_release(
            self.project, GitRepo(self.repo, None), ReleaseRef(package.id, package.version, tag), authority="local"
        )
        ref = PackageRef.with_inputs(package.id, package.version, tag, {"setting": "old"})
        save_state(
            self.project,
            State(
                project_name="plans",
                source=GitSource("local"),
                target=TargetState(host="203.0.113.1", bootstrap_complete=True, core=ref),
            ),
        )
        merge_secret_values(self.project, "core-test", {"access_key": "initial-secret"})
        self.executed = []
        popen = subprocess.Popen

        def execute(argv, **kwargs):
            if argv[0] != "ansible-playbook":
                return popen(argv, **kwargs)
            variables = ansible_vars(argv)
            self.executed.append(variables)
            return SimpleNamespace(stdout=io.StringIO("synthetic execution\n"), wait=lambda: 0)

        self.enterContext(mock.patch("subprocess.Popen", side_effect=execute))

    def plan(self, setting, secret=None):
        fields = {"input_setting": setting, "version": "1.0.0", "_csrf": self.csrf()}
        if secret is not None:
            fields["secret_access_key"] = secret
        response = self.post("/target/core-test/plan/apply", **fields)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1]

    def confirm(self, token):
        response = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
        if response.status_code == 303:
            self.assertIn('"status": "success"', self.client.get(self.events_of(response)).get_data(as_text=True))
        return response

    def test_emptied_inputs_replace_saved_values_with_the_default_or_nothing(self):
        manifest_path = self.repo / "packages/core-test/module.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["inputs"].append(dict(id="paths", type="string"))
        manifest_path.write_text(yaml.safe_dump(manifest))
        package, _ = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        state = load_state(self.project)
        installed = state.target.core
        saved = {"setting": "custom", "paths": "/webhook/open"}
        core = PackageRef.with_inputs(installed.id, installed.version, installed.release_tag, saved)
        save_state(self.project, replace(state, target=replace(state.target, core=core)))

        response = self.post(
            "/target/core-test/plan/apply", version=package.version, input_setting="", input_paths="", _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        token = re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1]
        self.assertEqual(self.confirm(token).status_code, 303)
        self.assertEqual(load_state(self.project).target.core.input_values, {"setting": "old"})

    def test_same_release_apply_invalidates_older_input_plan(self):
        earlier = self.plan("earlier")
        later = self.plan("later")
        self.assertEqual(self.confirm(later).status_code, 303)
        count = len(self.executed)
        self.assertEqual(self.confirm(earlier).status_code, 409)
        self.assertEqual(len(self.executed), count)
        self.assertEqual(load_state(self.project).target.core.input_values, {"setting": "later"})

    def test_entered_secrets_wait_for_the_confirmation_and_the_first_confirmed_plan_wins(self):
        import base64

        earlier = self.plan("earlier", "earlier-secret")
        later = self.plan("later", "later-secret")
        self.assertEqual(load_secrets(self.project, "core-test", ("access_key",))["access_key"], "initial-secret")
        for token in (earlier, later):
            raw = token.split(".")[0]
            envelope = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
            self.assertNotIn("earlier-secret", envelope)
            self.assertNotIn("later-secret", envelope)
        self.assertEqual(self.confirm(earlier).status_code, 303)
        self.assertTrue(all(values["access_key"] == "earlier-secret" for values in self.executed))
        self.assertEqual(load_secrets(self.project, "core-test", ("access_key",))["access_key"], "earlier-secret")
        count = len(self.executed)
        self.assertEqual(self.confirm(later).status_code, 409)  # state and stored secret changed since
        self.assertEqual(len(self.executed), count)

    def test_a_cancelled_plan_keeps_the_saved_secret_and_names_the_change_it_would_make(self):
        stored = (self.project / "secrets.age").read_bytes()
        response = self.post(
            "/target/core-test/plan/apply",
            version="1.0.0",
            input_setting="old",
            secret_access_key="rotated-secret",
            _csrf=self.csrf(),
        )
        page = response.get_data(as_text=True)
        self.assertIn("neu, ersetzt den gespeicherten Wert", page)
        self.assertIn("Das alte Secret ist danach nicht mehr gespeichert.", page)
        self.assertNotIn("rotated-secret", page)
        self.client.get("/packages/core-test")  # "Abbrechen" leads back without confirming
        self.assertEqual((self.project / "secrets.age").read_bytes(), stored)
        self.assertEqual(self.executed, [])
        self.post("/projects/close", _csrf=self.csrf())
        self.assertEqual(self.app.config["VPSMITH_HELD_SECRETS"], {})  # never outlives its project session

    def test_a_pattern_checks_an_entered_secret_and_leaves_a_stored_one_alone(self):
        manifest_path = self.repo / "packages/core-test/module.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["secrets"][0]["pattern"] = ".{40,}"  # longer than the stored value
        manifest_path.write_text(yaml.safe_dump(manifest))
        candidate, _ = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")

        def review(secret):
            return self.post(
                "/target/core-test/plan/apply",
                version=candidate.version,
                form_name="apply",
                input_setting="old",
                secret_access_key=secret,
                _csrf=self.csrf(),
            )

        self.assertEqual(review("").status_code, 200)
        self.assertEqual(review("x" * 40).status_code, 200)
        refused = review("too short")
        self.assert_response(refused, 400, "Ungültiger Wert: access_key", Absent("too short"))
        self.assertEqual(self.executed, [])

    def test_unused_secret_change_does_not_invalidate_plan(self):
        token = self.plan("next")
        merge_secret_values(self.project, "core-test", {"unused_key": "unrelated-value"})
        self.assertEqual(self.confirm(token).status_code, 303)

    def test_update_binds_snapshot_release_secrets_before_any_target_work(self):
        manifest_path = self.repo / "packages/core-test/module.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["persistent_paths"] = ["/srv/core-test"]
        manifest_path.write_text(yaml.safe_dump(manifest))
        installed, tag = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        state = load_state(self.project)
        ref = PackageRef.with_inputs(installed.id, installed.version, tag, {"setting": "old"})
        save_state(self.project, replace(state, target=replace(state.target, core=ref)))
        manifest.update(version=installed.version, secrets=[])
        manifest_path.write_text(yaml.safe_dump(manifest))
        candidate, _ = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")

        def update_plan():
            response = self.post("/target/core-test/plan/apply", version=candidate.version, _csrf=self.csrf())
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            return re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1]

        token = update_plan()
        # Another confirmed plan stored a new value of a secret only the snapshot's old release uses.
        merge_secret_values(self.project, "core-test", {"access_key": "changed-old-only-secret"})
        with mock.patch("vpsmith.platform.backup_manager.BackupManager.create") as snapshot:
            self.assertEqual(self.confirm(token).status_code, 409)
            snapshot.assert_not_called()
            self.assertEqual(self.executed, [])
            self.assertEqual(self.confirm(update_plan()).status_code, 303)
            snapshot.assert_called_once()
            self.assertEqual(snapshot.call_args.args[0].release_tag, tag)
            self.assertEqual(load_state(self.project).target.core.version, candidate.version)

    def test_input_names_round_trip_independently_of_controls_and_secrets(self):
        manifest_path = self.repo / "packages/core-test/module.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["inputs"] = [
            dict(id="version", type="string"),
            dict(id="csrf", type="integer"),
            dict(id="secret_access_key", type="choice", choices=["a", "b"]),
            dict(id="input_version", type="boolean"),
        ]
        manifest_path.write_text(yaml.safe_dump(manifest))
        package, _ = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        page = self.post("/target/core-test/plan/apply", version=package.version, _csrf=self.csrf()).text
        for spec in manifest["inputs"]:  # the review of the update has the fields
            self.assertIn(f'name="input_{spec["id"]}"', page)
        fields = dict(
            version=package.version,
            _csrf=self.csrf(),
            input_version="operator value",
            input_csrf="42",
            input_secret_access_key="b",
            input_input_version="true",
            secret_access_key="independent-secret",
        )
        for key, invalid in (("input_csrf", "not-integer"), ("input_secret_access_key", "not-choice")):
            self.assertEqual(self.post("/target/core-test/plan/apply", **{**fields, key: invalid}).status_code, 400)
        response = self.post("/target/core-test/plan/apply", **fields)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        token = re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1]
        self.assertEqual(self.confirm(token).status_code, 303)
        ref = load_state(self.project).target.core
        self.assertEqual(ref.version, package.version)
        self.assertEqual(
            ref.input_values,
            {"version": "operator value", "csrf": 42, "secret_access_key": "b", "input_version": True},
        )
        self.assertTrue(all(values["access_key"] == "independent-secret" for values in self.executed))

    def test_unrestorable_snapshot_blocks_update_and_reports_its_cause(self):
        from vpsmith.platform.backup import BackupError

        manifest_path = self.repo / "packages/core-test/module.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["persistent_paths"] = ["/srv/core-test"]
        manifest_path.write_text(yaml.safe_dump(manifest))
        candidate, _ = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        response = self.post("/target/core-test/plan/apply", version=candidate.version, _csrf=self.csrf())
        self.assertEqual(response.status_code, 200)
        token = re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1]
        message = "storage archive contains an unsupported file type"
        with (
            mock.patch(
                "vpsmith.platform.backup_manager.BackupManager._validate_storage_archive",
                side_effect=BackupError(message),
            ),
            mock.patch("vpsmith.platform.workflows.run_operation") as apply,
        ):
            response = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
            events = self.events_of(response)
            output = self.client.get(events).get_data(as_text=True)
            self.assertIn('"status": "failed"', output)
            self.assertIn(message, output)
            apply.assert_not_called()
        self.assertEqual(load_state(self.project).target.core.version, "1.0.0")
        entries = [json.loads(line) for line in (self.project / "history/operations.jsonl").read_text().splitlines()]
        reported = f"The backup before the update failed, the update did not run: {message}"
        self.assertEqual(
            (entries[-1]["operation"], entries[-1]["status"], entries[-1]["error"]), ("apply", "failed", reported)
        )
