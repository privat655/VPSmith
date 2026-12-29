"""A new server for the same project: "Neuer Server", the guided rebuild, the backup reminders and a new SSH key."""

import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml
from support import STUB_PLAYBOOK, Absent, StudioTestBase, local_release, plan_token

from vpsmith.platform.bootstrap import ensure_ssh_keypair
from vpsmith.platform.gitsync import initialize_repository
from vpsmith.platform.history import HistoryEntry, append_history, read_history
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.state import load_state, save_state
from vpsmith.studio.overview_page import app_url, export_reminder

OLD_HOST, NEW_HOST = "203.0.113.1", "203.0.113.20"


class RebuildTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("rebuild", password="synthetic password")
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
            secrets=[],
            persistent_paths=["/srv/core-test"],
        )
        (root / "module.yaml").write_text(yaml.safe_dump(manifest))
        (root / "cloud-init.yaml.j2").write_text("#cloud-config\n# setting={{ setting }}\n# key={{ ssh_public_key }}\n")
        for operation in ("apply", "validate"):
            (root / f"ansible/{operation}.yml").write_text(STUB_PLAYBOOK)
        package = local_release(self.project, self.repo, "core-test")
        self.core = PackageRef.with_inputs(package.id, package.version, package.release_tag, {"setting": "kept"})
        save_state(
            self.project,
            State(
                project_name="rebuild",
                source=GitSource("local"),
                target=TargetState(host=OLD_HOST, bootstrap_complete=True, core=self.core, desired_core=self.core),
            ),
        )
        for operation in ("bootstrap", "apply", "validate"):
            self.record(operation)

    def record(self, operation: str) -> None:
        append_history(
            self.project, HistoryEntry("0" * 32, operation, "core-test", "1.0.0", "success", 0, "logs/x.log")
        )

    def host_key(self) -> str:
        key = Path(self.enterContext(tempfile.TemporaryDirectory())) / "host"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        return " ".join(Path(f"{key}.pub").read_text().split()[:2])

    def remember_host_key(self, host: str, key: str | None = None) -> Path:
        known_hosts = self.project / "ssh" / "known_hosts"
        known_hosts.parent.mkdir(mode=0o700, exist_ok=True)
        with known_hosts.open("a", encoding="utf-8") as handle:
            handle.write(f"{host} {key or self.host_key()}\n")
        return known_hosts

    def assert_forgotten(self, known_hosts: Path, host: str) -> None:
        """The file `known_hosts` has no key of the host."""
        lookup = subprocess.run(["ssh-keygen", "-F", host, "-f", str(known_hosts)], capture_output=True)
        self.assertNotEqual(lookup.returncode, 0)

    def plan(self, **form) -> str:
        response = self.post("/target/retarget/plan", _csrf=self.csrf("/settings"), **form)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        page = response.get_data(as_text=True)
        self.assertIn(NEW_HOST, page)
        self.assertIn("Diese Sicherungen spielst du zurück:", page)
        return plan_token(page)

    def test_a_new_server_needs_a_confirmed_plan_and_keeps_the_installed_state(self):
        known_hosts = self.remember_host_key(OLD_HOST)
        self.assertIn('action="/target/retarget/plan"', self.client.get("/settings").get_data(as_text=True))
        unconfirmed = self.post("/target/confirm", plan_token=self.plan(host=NEW_HOST), _csrf=self.csrf())
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertEqual(load_state(self.project).target.host, OLD_HOST)

        response = self.post("/target/confirm", plan_token=self.plan(host=NEW_HOST), confirmed="yes", _csrf=self.csrf())
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        self.assertEqual(response.headers["Location"], "/setup?done=retarget")
        target = load_state(self.project).target
        self.assertEqual((target.host, target.bootstrap_complete), (NEW_HOST, False))
        self.assertEqual((target.core, target.desired_core), (self.core, self.core))
        self.assert_forgotten(known_hosts, OLD_HOST)  # Studio forgets the key of the previous server
        action = read_history(self.project)[-1]  # "Verlauf" names the new server
        self.assertEqual((action["operation"], action["status"]), ("retarget", "success"))
        self.assertIn(f"{OLD_HOST}:22 → vpsmith@{NEW_HOST}:22", (self.project / action["log_path"]).read_text())
        cloud_init = (self.project / "cloud-init.user.yaml").read_text()
        self.assertIn("setting=kept", cloud_init)  # rendered from the installed Core and its saved inputs
        self.assertIn("ssh-ed25519", cloud_init)
        setup = self.client.get("/setup?done=retarget").get_data(as_text=True)
        self.assert_contains(setup, "Neuer Server gespeichert.", "durch den Neuaufbau", "setting=kept")
        self.assertEqual(self.post("/target/retarget/plan", host=NEW_HOST, _csrf=self.csrf()).status_code, 409)

    def test_the_overview_always_offers_one_check_of_all_packages_while_they_are_on_the_server(self):
        button = 'action="/target/validate-all"'
        self.assertEqual(self.client.get("/target").text.count(button), 1)
        with mock.patch("vpsmith.platform.overview.STALE_VALIDATION_DAYS", -1):  # the notice has the button now
            self.assert_page("/target", "Eine Prüfung ist fällig.")
            self.assertEqual(self.client.get("/target").text.count(button), 1)
        self.post("/target/confirm", plan_token=self.plan(host=NEW_HOST), confirmed="yes", _csrf=self.csrf())
        state = load_state(self.project)
        save_state(self.project, replace(state, target=replace(state.target, bootstrap_complete=True)))
        self.record("bootstrap")
        self.assert_page("/target", "wieder installieren", Absent(button))  # the new server has no package yet

    def test_the_host_name_of_a_core_is_no_page(self):
        ref = PackageRef.with_inputs("demo", "1.0.0", "vpsmith/demo/1.0.0", {"hostname": "demo.example.org"})
        self.assertEqual(app_url(ref, "app"), "https://demo.example.org")
        self.assertIsNone(app_url(ref, "core"))
        self.assertIsNone(app_url(None, "app"))

    def move_to(self, offered_key: str) -> tuple[str, str]:
        """Plan and confirm "Gleicher Server" while the new address answers with ``offered_key``."""

        def ping(context, *_):
            self.remember_host_key(context.target.host, offered_key)  # the line that OpenSSH writes with `accept-new`
            return subprocess.CompletedProcess([], 0, stdout="ok: [managed]\n")

        planned = self.post("/target/retarget/plan", change="same-server", host=NEW_HOST, _csrf=self.csrf("/settings"))
        page = planned.get_data(as_text=True)
        token = plan_token(page)
        with mock.patch("vpsmith.platform.workflows.run_playbook", side_effect=ping):
            started = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
            events = self.events(started)
        return page, events

    def test_the_same_server_under_a_new_address_keeps_everything_once_it_shows_the_known_host_key(self):
        key = self.host_key()
        self.remember_host_key(OLD_HOST, key)
        page, events = self.move_to(key)
        self.assert_contains(
            page,
            "Neue Adresse für den Server",
            "SHA256:",  # the fingerprint the check expects
            Absent("Diese Sicherungen spielst du zurück"),
        )
        self.assertIn('"status": "success"', events)
        target = load_state(self.project).target
        self.assertEqual((target.host, target.bootstrap_complete, target.core), (NEW_HOST, True, self.core))
        self.assertFalse((self.project / "cloud-init.user.yaml").exists())  # nothing is rebuilt
        self.assertNotIn("Neuer Server", self.client.get("/target").get_data(as_text=True))

    def test_another_host_key_under_the_new_address_keeps_the_old_connection(self):
        known_hosts = self.remember_host_key(OLD_HOST)
        _page, events = self.move_to(self.host_key())
        self.assertIn('"status": "failed"', events)
        self.assertEqual(load_state(self.project).target.host, OLD_HOST)
        self.assert_forgotten(known_hosts, NEW_HOST)  # Studio forgets the key of the other server again

    def test_a_host_key_reset_forgets_the_key_and_is_recorded(self):
        known_hosts = self.remember_host_key(OLD_HOST)
        planned = self.post("/target/host-key-reset/plan", _csrf=self.csrf("/settings")).get_data(as_text=True)
        token = plan_token(planned)
        response = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
        self.assertEqual(response.headers["Location"], "/settings?done=host-key-reset")
        self.assert_forgotten(known_hosts, OLD_HOST)
        action = read_history(self.project)[-1]
        self.assertEqual(action["operation"], "host-key-reset")
        self.assertIn(f"Forgot the host key of {OLD_HOST}:22", (self.project / action["log_path"]).read_text())

    def rotate(self, failing=()):
        """Plan and confirm "SSH-Schlüssel erneuern" with recorded runs; ``failing`` names the steps that fail."""
        ensure_ssh_keypair(self.project)
        store, steps = self.app.config["VPSMITH_CONTAINERS"], []
        seal = store.persist

        def run(context, playbook, inputs=None):
            inputs, private_key = inputs or {}, context.private_key
            step = (Path(playbook).name, inputs.get("vpsmith_key_state"), "new key" if private_key else "project key")
            steps.append((*step, inputs.get("vpsmith_public_key")))
            return subprocess.CompletedProcess([], 2 if step in failing else 0, stdout="synthetic run\n")

        def sealed(*args, **kwargs):
            steps.append(("seal",))
            return seal(*args, **kwargs)

        page = self.post("/target/ssh-key/plan", _csrf=self.csrf("/settings")).get_data(as_text=True)
        token = plan_token(page)
        with (
            mock.patch("vpsmith.platform.workflows.run_playbook", side_effect=run),
            mock.patch.object(store, "persist", side_effect=sealed),
        ):
            started = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
            events = self.events(started)
        self.result = self.client.get(started.headers["Location"] + "/result").get_data(as_text=True)
        return page, steps, events

    def public_key(self):
        return (self.project / "ssh/id_ed25519.pub").read_text().strip()

    def test_a_new_ssh_key_is_tried_before_the_switch_and_the_old_one_is_revoked_last(self):
        ensure_ssh_keypair(self.project)
        old = self.public_key()
        self.assertIn('action="/target/ssh-key/plan"', self.client.get("/settings").get_data(as_text=True))
        page, steps, events = self.rotate()
        self.assertIn("SHA256:", page)  # the fingerprint of the key in use
        self.assertIn("Verbindung mit dem neuen Schlüssel testen", page)
        self.assertIn('"status": "success"', events)
        new = self.public_key()
        self.assertNotEqual(new, old)
        self.assertEqual(
            [step[:3] for step in steps],
            [
                ("authorized-key.yml", "present", "project key"),  # the old key authorizes the new one
                ("test-connection.yml", None, "new key"),
                ("seal",),  # the project uses the new key before the old one goes
                ("authorized-key.yml", "absent", "project key"),
                ("seal",),
            ],
        )
        self.assertEqual((steps[0][3], steps[3][3]), (new, old))
        cloud_init = (self.project / "cloud-init.user.yaml").read_text()
        self.assert_contains(cloud_init, new, Absent(old))  # a later new server authorizes the new key
        self.assertEqual(read_history(self.project)[-1]["operation"], "ssh-key-rotate")
        self.assertIn("Der neue SSH-Schlüssel ist aktiv", self.result)

    def test_a_new_ssh_key_that_does_not_connect_is_revoked_and_the_old_one_stays(self):
        ensure_ssh_keypair(self.project)
        old = self.public_key()
        _page, steps, events = self.rotate(failing={("test-connection.yml", None, "new key")})
        self.assert_contains(events, '"status": "failed"', "keeps the current one")
        self.assertEqual(self.public_key(), old)
        first = steps[:3]
        self.assertEqual(
            [step[:3] for step in first],
            [
                ("authorized-key.yml", "present", "project key"),
                ("test-connection.yml", None, "new key"),
                ("authorized-key.yml", "absent", "project key"),  # the new key goes again, with the old one
            ],
        )
        self.assertNotIn(("seal",), first)

    def test_an_old_ssh_key_that_stays_authorized_is_named_for_removal_by_hand(self):
        ensure_ssh_keypair(self.project)
        old = self.public_key()
        _page, _steps, events = self.rotate(failing={("authorized-key.yml", "absent", "project key")})
        self.assertEqual(read_history(self.project)[-1]["status"], "partial")
        self.assert_contains(
            self.result,
            "Der neue SSH-Schlüssel ist aktiv, der alte aber noch eingetragen",
            "Entferne die Zeile mit diesem Schlüssel",
        )
        new = self.public_key()
        self.assertNotEqual(new, old)  # the new key is in use
        self.assertIn(old.split()[1], events)  # the line to remove by hand

    def test_an_ssh_key_plan_is_bound_to_the_key_it_names(self):
        ensure_ssh_keypair(self.project)
        page = self.post("/target/ssh-key/plan", _csrf=self.csrf("/settings")).get_data(as_text=True)
        token = plan_token(page)
        for name in ("id_ed25519", "id_ed25519.pub"):
            (self.project / "ssh" / name).unlink()
        ensure_ssh_keypair(self.project)  # another key since the plan
        response = self.post("/target/confirm", plan_token=token, confirmed="yes", _csrf=self.csrf())
        self.assertEqual(response.status_code, 409)

    def test_without_a_known_host_key_the_same_server_cannot_be_confirmed(self):
        planned = self.post("/target/retarget/plan", change="same-server", host=NEW_HOST, _csrf=self.csrf("/settings"))
        page = planned.get_data(as_text=True)
        self.assertIn("Studio kennt den Host-Key des Servers noch nicht", page)
        self.assertNotIn('action="/target/confirm"', page)

    def test_a_rebuilt_target_is_guided_to_apply_first_and_guarded_against_snapshots_of_empty_packages(self):
        save_state(
            self.project,
            replace(load_state(self.project), target=replace(load_state(self.project).target, host=NEW_HOST)),
        )
        self.record("bootstrap")  # the new server passed its bootstrap check
        overview = self.client.get("/target").get_data(as_text=True)
        self.assertIn("Neuer Server: Synthetic Core wieder installieren", overview)
        self.assertNotIn("neue Sicherung", overview)  # never nudge towards a safety point of empty data
        for path in ("/target", "/packages", "/packages/core-test"):  # the same step everywhere
            self.assert_page(
                path,
                'action="/target/core-test/plan/apply"',
                "Wieder installieren",
                "<span>Server</span><strong>nicht installiert</strong>",
            )
        review = self.post("/target/core-test/plan/apply", version="1.0.0", _csrf=self.csrf())
        self.assert_response(
            review, 200, "<h1>Neuer Server: Synthetic Core wieder installieren</h1>", Absent("Zurück kommst du")
        )
        refused = self.post("/internal-snapshots/core-test", _csrf=self.csrf())
        self.assertEqual(refused.status_code, 409)
        self.assertIn("läuft dort noch nicht", refused.get_data(as_text=True))

    def test_the_overview_reminds_of_missing_safety_points_and_the_project_file(self):
        overview = self.client.get("/target").get_data(as_text=True)
        self.assertIn("Synthetic Core braucht eine neue Sicherung.", overview)
        self.assertIn('action="/internal-snapshots"', overview)
        self.assertIn("Die Projektdatei wurde noch nie exportiert.", overview)
        old = SimpleNamespace(
            state=load_state(self.project), last_b2_export="2020-01-01T00:00:00+00:00", backups_dir=self.project
        )
        self.assertIn("Die Projektdatei wurde zuletzt vor", export_reminder(old))
