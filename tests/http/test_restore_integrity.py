import io
import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml
from support import STUB_PLAYBOOK, Absent, StudioTestBase, ansible_vars, local_release, plan_token

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.backup import RETENTION, BackupError, BackupTools
from vpsmith.platform.backup_manager import BackupManager
from vpsmith.platform.gitsync import GitRepo, initialize_repository
from vpsmith.platform.history import HistoryEntry, append_history, read_history, runs
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.releases import ReleaseRef, materialize_release
from vpsmith.platform.state import load_state, save_state


@dataclass(frozen=True)
class Manifest:
    """The `module.yaml` of a synthetic package. The tuples give the paths and the ids that it declares."""

    package_id: str
    version: str = "1.0.0"
    kind: str = "app"
    paths: tuple = ()
    requires: tuple = ()
    inputs: tuple = ()
    secrets: tuple = ()

    def text(self):
        """The YAML text of the file."""
        fields = dict(
            schema=1,
            id=self.package_id,
            kind=self.kind,
            version=self.version,
            display_name=self.package_id,
            inputs=[dict(id=item, type="string", required=True) for item in self.inputs],
            secrets=[dict(id=item, source="generated") for item in self.secrets],
            persistent_paths=list(self.paths),
        )
        if self.kind == "core":
            fields["platform"] = dict(os="test", release="1", arch="test")
        else:
            fields.update(core="core-test", requires=list(self.requires))
        return yaml.safe_dump(fields)


class RestoreIntegrityTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("restore", password="synthetic password")
        self.project = self.app.config["VPSMITH_CONTAINERS"].current.path
        self.backups = self.app.config["VPSMITH_CONTAINERS"].current.backups
        self.repo = initialize_repository(self.project)
        self.executed = []
        self.failing = set()  # playbook names whose recorded run fails
        popen = subprocess.Popen
        run = subprocess.run

        def completed(argv, **kwargs):
            if argv[0] != "ansible-playbook":
                return run(argv, **kwargs)
            process = execute(argv, **kwargs)
            return subprocess.CompletedProcess(argv, process.wait(), "synthetic operation\n", "")

        def execute(argv, **kwargs):
            if argv[0] != "ansible-playbook":
                return popen(argv, **kwargs)
            values, name = ansible_vars(argv), Path(argv[-1]).name
            self.executed.append((name, values))
            code = 2 if name in self.failing else 0
            if name == "backup.yml" and not code:  # the fetched archive of a safety point, here empty
                empty = ["tar", "--zstd", "-cf", values["vpsmith_archive_local"], "--files-from", "/dev/null"]
                run(empty, check=True)
            return SimpleNamespace(stdout=io.StringIO("synthetic operation\n"), wait=lambda: code)

        self.enterContext(mock.patch("subprocess.Popen", side_effect=execute))
        self.enterContext(mock.patch("subprocess.run", side_effect=completed))
        self.core = self.release(Manifest("core-test", kind="core"))
        self.helper = self.release(Manifest("helper-app"))

    def release(self, manifest):
        """Write the package of the manifest with stub playbooks. Release it. Give the released package."""
        root = self.repo / "packages" / manifest.package_id
        (root / "ansible").mkdir(parents=True, exist_ok=True)
        if manifest.kind == "core":
            (root / "cloud-init.yaml.j2").write_text("#cloud-config\n")
        (root / "module.yaml").write_text(manifest.text())
        for operation in ("apply", "validate", "remove", "stop", "start"):
            (root / f"ansible/{operation}.yml").write_text(STUB_PLAYBOOK)
        return local_release(self.project, self.repo, manifest.package_id)

    def state(self, *apps):
        ref = lambda package: PackageRef(package.id, package.version, package.release_tag)
        save_state(
            self.project,
            State(
                project_name="restore",
                source=GitSource("local"),
                target=TargetState(
                    host="203.0.113.1", bootstrap_complete=True, core=ref(self.core), apps=tuple(map(ref, apps))
                ),
            ),
        )

    def manager(self):
        """The backup manager for the safety points of the target."""
        return BackupManager(self.project, AnsibleTarget("203.0.113.1", "vpsmith"), backups=self.backups)

    def snapshot(self, *, requires=()):
        old = self.release(Manifest("restore-app", requires=requires))
        self.state(old, self.helper)
        artifact = self.manager().create(old)
        current = self.release(Manifest("restore-app", "2.0.0", paths=("/srv/restore-app/new-data",)))
        self.state(current)
        self.executed.clear()
        return artifact, current

    def date(self, archive, created_at):
        """Set the time the listing knows a safety point by (its cached manifest)."""
        cached = self.project / "snapshot-index" / f"{archive.name}.manifest.json"
        cached.write_text(json.dumps({**json.loads(cached.read_text()), "created_at": created_at}))

    def plan(self, artifact):
        response = self.post("/internal-snapshots/restore/plan", snapshot=artifact.name, _csrf=self.csrf())
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_data(as_text=True)

    def send_confirmation(self, page):
        """Send the confirmation for the restore plan on the page. Give the response."""
        return self.post(
            "/internal-snapshots/restore/confirm", plan_token=plan_token(page), confirmed="yes", _csrf=self.csrf()
        )

    def confirm(self, page):
        response = self.send_confirmation(page)
        if response.status_code == 303:
            self.assertIn('"status": "success"', self.events(response))
        return response

    def playbooks(self):
        """The names of the recorded playbooks, in their sequence."""
        return [name for name, _ in self.executed]

    def assert_planned(self, page, *parts):
        """The plan page has each part, but no `Absent` part. Studio started no playbook."""
        self.assert_contains(page, *parts)
        self.assertEqual(self.executed, [])

    def assert_failed(self, response, error):
        """The operation that the response started ends with the status `failed`. Its error has the text."""
        events = self.events(response)
        complete = json.loads(events.split("event: complete\ndata: ", 1)[1].split("\n", 1)[0])
        self.assertEqual(complete["status"], "failed")
        self.assertIn(error, complete["error"])

    def test_empty_snapshot_plan_lists_current_paths_that_execution_deletes(self):
        artifact, _ = self.snapshot()
        page = self.plan(artifact)
        self.assert_planned(
            page, "/srv/restore-app/new-data", "ohne Ersatz", "Aktuellen Stand als neuen Sicherheitspunkt sichern"
        )
        self.assertEqual(self.confirm(page).status_code, 303)
        self.assertEqual(self.playbooks(), ["stop.yml", "backup.yml", "restore.yml", "apply.yml", "validate.yml"])
        for step in (1, 2):  # the current data is saved, then replaced
            self.assertEqual(self.executed[step][1]["vpsmith_persistent_paths"], ["/srv/restore-app/new-data"])
        self.assertEqual(self.executed[2][1]["vpsmith_archive_paths"], [])  # its release declares no path to extract
        self.assertEqual(load_state(self.project).target.apps[0].version, "1.0.0")
        [*_, (run, steps)] = runs(read_history(self.project))  # "Aktivitäten" names the restore, its steps below
        self.assertEqual((run["operation"], run["status"]), ("restore", "success"))
        self.assertEqual([step["operation"] for step in steps], ["stop", "apply", "validate"])

    def test_the_plan_shows_the_code_of_the_older_release_a_restore_applies(self):
        from vpsmith.platform import gitsync

        artifact, _ = self.snapshot()
        original = gitsync._git

        def offline(repo, arguments, **kwargs):
            if arguments[0] in {"fetch", "ls-remote", "pull", "push"}:
                raise AssertionError("a restore plan must not need GitHub")
            return original(repo, arguments, **kwargs)

        with mock.patch.object(gitsync, "_git", side_effect=offline):
            page = self.plan(artifact)
        self.assertIn("Code-Diff gegenüber dem installierten Stand 2.0.0", page)
        self.assertIn("-version: 2.0.0", page)
        self.assertIn("+version: 1.0.0", page)

    def test_the_plan_names_the_inputs_a_restore_sets_back(self):
        """E2-A: a restore applies the inputs of its safety point; the plan shows each one it changes."""
        package = self.release(Manifest("restore-app", paths=("/srv/restore-app/data",), inputs=("hostname",)))

        def install(hostname):
            ref = PackageRef.with_inputs(package.id, package.version, package.release_tag, {"hostname": hostname})
            core = PackageRef(self.core.id, self.core.version, self.core.release_tag)
            target = TargetState(host="203.0.113.1", bootstrap_complete=True, core=core, apps=(ref,))
            save_state(self.project, State(project_name="restore", source=GitSource("local"), target=target))

        install("a.example.com")
        artifact = self.manager().create(package)
        install("b.example.com")  # "Konfiguration ändern" after the safety point
        page = self.plan(artifact)
        self.assert_contains(
            page,
            "hostname: b.example.com → <strong>a.example.com</strong>",
            "Die heutigen Werte wendest du danach mit „Konfiguration ändern“ wieder an.",
            Absent("Code-Diff"),  # the same release: only data and inputs change
        )
        self.assertEqual(self.confirm(page).status_code, 303)
        self.assertEqual(load_state(self.project).target.apps[0].input_values, {"hostname": "a.example.com"})

    def adopt(self, **form):
        """Plan the first apply of restore-app on this VPS, adopted without Cloud-init, and confirm it with ``form``."""
        package = self.release(Manifest("restore-app", paths=("/srv/restore-app/data",)))
        self.state()  # only the Core is installed, and no desired Core: an adopted VPS
        plan = self.post("/target/restore-app/plan/apply", version=package.version, _csrf=self.csrf())
        page = plan.get_data(as_text=True)
        response = self.post("/target/confirm", plan_token=plan_token(page), confirmed="yes", _csrf=self.csrf(), **form)
        return page, self.events(response)

    def test_the_first_apply_on_an_adopted_vps_can_save_the_data_it_finds_there_first(self):
        page, events = self.adopt(adopt_snapshot="yes")
        self.assert_contains(
            page,
            "Bestand vorher sichern",
            "Bestand als Sicherheitspunkt sichern, wenn unten gewählt",
            "Rückweg mit „Bestand vorher sichern“: dessen Sicherheitspunkt unter Sicherungen zurückspielen. Ohne: "
            "Package entfernen",
        )
        self.assertIn('"status": "success"', events)
        names = self.playbooks()
        self.assertLess(names.index("backup.yml"), names.index("apply.yml"))
        [saved] = self.manager().snapshots()
        self.assertEqual((saved.info.package_id, saved.info.cause), ("restore-app", "update"))  # kept until it ran
        self.assertEqual([ref.id for ref in load_state(self.project).target.apps], ["restore-app"])

    def test_without_the_choice_the_first_apply_on_an_adopted_vps_saves_nothing(self):
        _page, events = self.adopt()
        self.assertIn('"status": "success"', events)
        self.assertNotIn("backup.yml", self.playbooks())

    def test_a_failed_safety_point_of_the_existing_data_applies_nothing(self):
        self.failing.add("backup.yml")  # for example a path the VPS does not have
        _page, events = self.adopt(adopt_snapshot="yes")
        self.assert_contains(
            events,
            '"status": "failed"',
            "sich nicht sichern, nichts wurde angewendet",  # the stream escapes the ß
        )
        self.assertNotIn("apply.yml", self.playbooks())
        self.assertEqual(load_state(self.project).target.apps, ())

    def test_an_adoption_chooses_the_release_the_vps_runs_and_is_warned_about_new_secrets(self):
        (self.repo / "packages/restore-app/ansible").mkdir(parents=True, exist_ok=True)
        (self.repo / "packages/restore-app/ansible/export-secrets.yml").write_text("- hosts: managed\n  tasks: []\n")
        older = self.release(Manifest("restore-app", secrets=("app_key",)))
        self.release(Manifest("restore-app", "2.0.0", secrets=("app_key",)))
        self.state()
        self.assert_page(
            "/packages/restore-app",
            "Secrets vom Bestand rückholen",
            "Ohne Rückholung erzeugt Studio fehlende generierte Secrets neu.",
            "Version, die auf dem VPS läuft",
            'name="version" value="2.0.0"',  # the newest, if the request names no other version
        )
        self.assert_page("/packages/restore-app?version=1.0.0", 'name="version" value="1.0.0"')
        plan = self.post("/target/restore-app/plan/apply", version=older.version, _csrf=self.csrf())
        self.assert_contains(
            plan.get_data(as_text=True),
            "wird mit der Bestätigung erzeugt. Achtung: Der Bestand auf dem VPS nutzt vermutlich einen eigenen Wert",
            Absent("Bestand vorher sichern"),  # no persistent paths, nothing to save
        )

    def test_a_secret_recovery_replaces_a_stored_value_only_after_a_confirmation(self):
        from vpsmith.platform.secrets import ensure_secret_values, load_secrets

        (self.repo / "packages/restore-app/ansible").mkdir(parents=True, exist_ok=True)
        (self.repo / "packages/restore-app/ansible/export-secrets.yml").write_text(STUB_PLAYBOOK)
        self.state(self.release(Manifest("restore-app", secrets=("app_key", "db_password"))))
        ensure_secret_values(self.project, {"app_key": "stored"}, ())
        on_target = {"app_key": "from-target", "db_password": "only-on-target"}
        self.enterContext(mock.patch.object(BackupManager, "_recovered_secrets", return_value=on_target))
        stored = lambda: load_secrets(self.project, ("app_key", "db_password"))

        response = self.post("/secrets/export/restore-app", _csrf=self.csrf())
        self.assertIn('"status": "success"', self.events(response))
        self.assertEqual(stored(), {"app_key": "stored", "db_password": "only-on-target"})
        self.assert_page(
            response.headers["Location"] + "/result",
            "Zurückgeholt: db_password",
            "Abweichend, nicht übernommen:</strong> app_key",
            'name="replace" value="yes"',
            Absent("Alle deklarierten Secrets sind zurückgeholt."),
        )
        unconfirmed = self.post("/secrets/export/restore-app", replace="yes", _csrf=self.csrf())
        self.assert_response(
            unconfirmed, 400, "Bestätige, dass die Werte vom Server die gespeicherten Secrets ersetzen."
        )
        self.assertEqual(stored()["app_key"], "stored")
        response = self.post("/secrets/export/restore-app", replace="yes", confirmed="yes", _csrf=self.csrf())
        self.assertIn('"status": "success"', self.events(response))
        self.assertEqual(stored(), on_target)
        self.assert_page(
            response.headers["Location"] + "/result",
            "Zurückgeholt: app_key, db_password",
            "Alle deklarierten Secrets sind zurückgeholt.",
            Absent("Abweichend"),
        )

    def test_missing_historical_dependency_blocks_before_target_execution(self):
        artifact, current = self.snapshot(requires=("helper-app",))
        page = self.plan(artifact)
        self.assert_planned(
            page, "Restore blockiert", "requires missing app helper-app", Absent("Replace-Restore bestätigen")
        )
        self.state(current, self.helper)
        self.assertEqual(self.confirm(self.plan(artifact)).status_code, 303)

    def test_changed_target_state_rejects_restore_confirmation(self):
        artifact, _ = self.snapshot()
        page = self.plan(artifact)
        state = load_state(self.project)
        save_state(self.project, replace(state, target=replace(state.target, port=2222)))
        self.assertEqual(self.confirm(page).status_code, 409)
        self.assertEqual(self.executed, [])

    def test_the_safety_point_a_restore_takes_first_keeps_the_one_it_restores(self):
        artifact, current = self.snapshot()
        manager = self.manager()
        newer = [manager.create(current) for _ in range(RETENTION - 1)]
        for day, archive in enumerate((artifact, *newer), start=1):  # the chosen one is the oldest of five
            self.date(archive, f"2026-01-0{day}T00:00:00+00:00")
        page = self.plan(artifact)
        self.assertNotIn("Zuerst Sicherheitspunkt", page)  # no separate run before the restore any more
        self.assertEqual(self.confirm(page).status_code, 303)
        remaining = {path.name for path in (self.backups / "internal").iterdir()}
        self.assertEqual(len(remaining), RETENTION + 1)  # the new one, and the restored one beyond the five
        self.assertTrue({artifact.name, *(archive.name for archive in newer)} <= remaining)

    def lost_safety_point(self):
        """Give the current release and the last safety point of the lost server.

        This safety point is newer than the safety point of `snapshot`.
        """
        artifact, current = self.snapshot()
        lost = self.manager().create(current)
        self.date(artifact, "2025-12-31T00:00:00+00:00")
        self.date(lost, "2026-01-01T00:00:00+00:00")
        return current, lost

    def record(self, operation, package):
        """Add a successful operation on the package to the history."""
        entry = HistoryEntry("0" * 32, operation, package.id, package.version, "success", 0, "logs/x.log")
        append_history(self.project, entry)

    def test_a_rebuilt_target_gets_its_data_back_without_saving_its_empty_state(self):
        current, lost = self.lost_safety_point()
        for operation in ("bootstrap", "apply"):  # the new server passed its check and got the installed release
            self.record(operation, current)
        self.executed.clear()
        page = self.plan(lost)
        self.assert_contains(
            page,
            Absent("Aktuellen Stand als neuen Sicherheitspunkt sichern"),
            "Auf dem neuen Ziel liegen noch keine Daten dieses Packages",
        )
        self.assertEqual(self.confirm(page).status_code, 303)
        self.assertEqual(self.playbooks(), ["stop.yml", "restore.yml", "apply.yml", "validate.yml"])
        # The new server extracts only the paths that the release of the safety point declares.
        self.assertEqual(self.executed[1][1]["vpsmith_archive_paths"], ["/srv/restore-app/new-data"])

    def test_the_overview_leads_a_rebuild_straight_to_the_restore_plan_of_its_safety_point(self):
        current, lost = self.lost_safety_point()
        for operation, package in (("bootstrap", self.core), ("apply", self.core), ("apply", current)):
            self.record(operation, package)
        overview = self.client.get("/target").get_data(as_text=True)
        self.assertIn("Neuaufbau: Daten von restore-app zurückspielen", overview)
        form = re.search(r'action="/internal-snapshots/restore/plan">(.*?)</form>', overview, re.S)[1]
        self.assertIn(f'name="snapshot" value="{lost.name}"', form)  # this safety point, not the older one
        self.assertIn("Restore planen", form)
        self.assertIn("Auf dem neuen Ziel liegen noch keine Daten dieses Packages", self.plan(lost))

    def test_a_restore_whose_safety_point_fails_does_not_run(self):
        artifact, _ = self.snapshot()
        self.failing = {"backup.yml"}
        response = self.send_confirmation(self.plan(artifact))
        self.assert_failed(response, "Sicherheitspunkt des aktuellen Stands fehlgeschlagen, der Restore lief nicht")
        self.assertEqual(self.playbooks(), ["stop.yml", "backup.yml", "start.yml"])
        self.assertEqual(load_state(self.project).target.apps[0].version, "2.0.0")

    def test_a_safety_point_stays_when_its_package_fails_the_check_afterwards(self):
        self.state(self.helper)
        self.failing = {"validate.yml"}
        response = self.post(f"/internal-snapshots/{self.helper.id}", _csrf=self.csrf())
        self.assert_failed(response, "bestand die Prüfung nach dem Sicherheitspunkt nicht; der Sicherheitspunkt bleibt")
        self.assertEqual(len(list((self.backups / "internal").glob("helper-app-*.tar.age"))), 1)
        [(run, steps)] = runs(read_history(self.project))
        self.assertEqual((run["operation"], run["status"]), ("snapshot", "partial"))
        self.assertEqual([step["operation"] for step in steps], ["validate"])

    def test_a_check_of_one_step_stays_one_entry(self):
        self.state(self.helper)
        response = self.post(f"/target/{self.helper.id}/validate", _csrf=self.csrf())
        self.assertIn('"status": "success"', self.events(response))
        self.assertEqual([entry["operation"] for entry in read_history(self.project)], ["validate"])
        # Every log belongs to an entry: a run of one step keeps no second log, a run of several its own.
        response = self.post(f"/internal-snapshots/{self.helper.id}", _csrf=self.csrf())
        self.assertIn('"status": "success"', self.events(response))
        history = read_history(self.project)
        self.assertEqual([entry["operation"] for entry in history], ["validate", "validate", "snapshot"])
        logs = {path.name for path in (self.project / "logs").iterdir()}
        self.assertEqual(logs, {Path(entry["log_path"]).name for entry in history})

    def test_a_failed_restore_says_how_far_it_got(self):
        artifact, _ = self.snapshot()
        # In this order the state stays restorable: only a passed apply records the restored release.
        for failing, reached in (
            ("restore.yml", "restore-app ist gestoppt, die Pfade können teilweise gelöscht sein"),
            ("apply.yml", "die Daten sind bereits ersetzt, restore-app läuft womöglich nicht"),
            ("validate.yml", "Daten und Freigabe 1.0.0 sind zurückgespielt, nur die Prüfung schlug fehl"),
        ):
            with self.subTest(failing=failing):
                self.failing = {failing}
                self.assert_failed(self.send_confirmation(self.plan(artifact)), reached)

    def test_direct_restore_checks_dependencies_before_stop(self):
        artifact, _ = self.snapshot(requires=("helper-app",))
        resolver = lambda identifier, version, tag: materialize_release(
            self.project, GitRepo(self.repo, None), ReleaseRef(identifier, version, tag), authority="local"
        )
        manager = BackupManager(
            self.project,
            AnsibleTarget("203.0.113.1", "vpsmith"),
            backups=self.backups,
            tools=BackupTools(release_resolver=resolver),
        )
        with self.assertRaisesRegex(BackupError, "requires missing app helper-app"):
            manager.restore(artifact)
        self.assertEqual(self.executed, [])
