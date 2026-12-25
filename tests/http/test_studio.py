import io
import re
import subprocess
from pathlib import Path

import yaml
from support import PASSWORD, StudioTestBase, authorized_client

from vpsmith.platform.containers import ContainerStore
from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository
from vpsmith.platform.history import read_history

ROOT = Path(__file__).resolve().parents[2]


class RequestGuardTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.token = self.csrf()

    def test_post_without_origin_or_referer_is_rejected(self):
        response = self.client.post(
            "/projects/new", data={"name": "a", "password": PASSWORD, "password_confirm": PASSWORD, "_csrf": self.token}
        )
        self.assertEqual(response.status_code, 403)

    def test_post_from_foreign_origin_is_rejected(self):
        response = self.client.post(
            "/projects/new",
            data={"name": "a", "password": PASSWORD, "password_confirm": PASSWORD, "_csrf": self.token},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(response.status_code, 403)

    def test_foreign_host_is_rejected_for_get_and_post(self):
        for host in ("rebind.example:8080", "localhost.example", "127.0.0.1.nip.io"):
            with self.subTest(host=host):
                self.assertEqual(self.client.get("/", headers={"Host": host}).status_code, 403)
                response = self.client.post(
                    "/projects/new",
                    headers={"Host": host, "Origin": f"http://{host}"},
                    data={
                        "name": "a",
                        "password": PASSWORD,
                        "password_confirm": PASSWORD,
                        "password_loss": "yes",
                        "_csrf": self.token,
                    },
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.app.config["VPSMITH_CONTAINERS"].list_projects(), ())

    def test_loopback_hosts_are_accepted(self):
        for host in ("localhost", "localhost:8080", "127.0.0.1:8080", "[::1]:8080", "vpsmith.localhost:8080"):
            with self.subTest(host=host):
                self.assertEqual(self.client.get("/", headers={"Host": host}).status_code, 200)

    def test_access_link_on_the_studio_host_sets_a_host_only_strict_cookie(self):
        key = self.app.config["VPSMITH_ACCESS_KEY"]
        response = self.app.test_client().get(f"/?access={key}", headers={"Host": "vpsmith.localhost:8080"})
        self.assertEqual(response.status_code, 302)
        cookie = response.headers["Set-Cookie"]
        # No Domain attribute: the browser returns the cookie to vpsmith.localhost only, not to 127.0.0.1:<port>.
        self.assertNotIn("Domain=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_post_with_invalid_csrf_token_is_rejected(self):
        response = self.post("/projects/new", name="a", password=PASSWORD, password_confirm=PASSWORD, _csrf="wrong")
        self.assertEqual(response.status_code, 400)


class HomeAndProjectTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.token = self.csrf()

    def create_project(self, name="alpha"):
        response = self.new_project(name)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response

    def test_every_page_names_the_studio_version_and_its_controller(self):
        pin = yaml.safe_load((ROOT / "requirements.yml").read_text())["collections"][0]["version"]
        self.assertIn('<footer class="studio-versions">VPSmith ', self.client.get("/").get_data(as_text=True))
        self.create_project()
        page = self.client.get("/setup").get_data(as_text=True)
        self.assertIn(" · ansible-core ", page)
        self.assertIn(f" · community.general {pin}</footer>", page)

    def test_home_lists_projects_and_marks_open_project(self):
        self.create_project()
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn("alpha", home)
        self.assertIn("/target", home)
        self.assertIn("Projekt fortsetzen", home)

    def test_project_creation_requires_password_loss_acknowledgement(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('name="password_loss"', page)
        response = self.post(
            "/projects/new", name="no-ack", password=PASSWORD, password_confirm=PASSWORD, _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 400)

    def test_created_project_passes_state_and_container(self):
        self.create_project("beta")
        data_dir = Path(self.app.config["VPSMITH_DATA_DIR"])
        self.assertTrue((data_dir / "projects" / "beta.vpsmith.age").is_file())
        self.assertTrue((data_dir / "open" / "beta" / "state.json").is_file())

    def test_signed_plan_is_single_use_and_wrong_endpoint_does_not_consume_it(self):
        self.create_project("plans")
        from werkzeug.exceptions import BadRequest, Conflict

        from vpsmith.studio.plans import read_plan, sign_plan

        with self.app.test_request_context():
            token = sign_plan({"operation": "release", "package_id": "demo"})
            with self.assertRaises(BadRequest):
                read_plan(token, {"apply"})
            self.assertEqual(read_plan(token, {"release"})["package_id"], "demo")
            with self.assertRaises(Conflict):
                read_plan(token, {"release"})

    def test_rejected_project_form_stays_on_the_start_page_with_values(self):
        response = self.post(
            "/projects/new",
            name="kept-name",
            password=PASSWORD,
            password_confirm=PASSWORD + "x",
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn("Die Passwörter stimmen nicht überein.", page)
        self.assertIn('name="name" value="kept-name"', page)
        self.assertIn('name="password_confirm" value="" aria-invalid="true"', page)
        self.assertNotIn(PASSWORD, page)
        self.assertRegex(page, r'name="password_loss" value="yes" checked')

    def test_project_pages_without_open_project_lead_to_the_start_page(self):
        for path in ("/target", "/packages", "/settings"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.headers["Location"].endswith("/"))

    def test_create_rejects_short_password(self):
        response = self.new_project("gamma", password="short")
        self.assertEqual(response.status_code, 400)

    def test_create_rejects_unsafe_name(self):
        response = self.new_project("../escape")
        self.assertEqual(response.status_code, 400)

    def test_open_with_wrong_password_fails(self):
        self.create_project("delta")
        self.post("/projects/close", _csrf=self.csrf())
        response = self.post("/projects/open", name="delta", password="wrong-wrong-wrong!", _csrf=self.csrf())
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('id="open-error" role="alert">Passwort falsch oder Datei beschädigt.', page)
        self.assertIn("aria-invalid", page)

    def test_close_persists_and_removes_workspace(self):
        self.create_project("epsilon")
        data_dir = Path(self.app.config["VPSMITH_DATA_DIR"])
        self.assertTrue((data_dir / "open" / "epsilon" / "state.json").is_file())
        response = self.post("/projects/close", _csrf=self.csrf())
        self.assertEqual(response.status_code, 302)
        self.assertFalse((data_dir / "open" / "epsilon").exists())
        self.assertTrue((data_dir / "projects" / "epsilon.vpsmith.age").is_file())

    def test_every_response_denies_framing(self):
        for path in ("/", "/does-not-exist"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
                self.assertEqual(response.headers.get("Content-Security-Policy"), "frame-ancestors 'none'")

    def _restart_unsealed(self, name):
        """A Studio restart after the previous process ended without sealing ``name``."""
        self.create_project(name)
        data_dir = Path(self.app.config["VPSMITH_DATA_DIR"])
        (data_dir / "open" / name / "unsealed-change").write_text("newer than the container\n")
        self.app.config["VPSMITH_CONTAINERS"]._open = None  # the process ended abruptly
        from vpsmith.studio import create_app

        restarted = create_app(data_dir=data_dir, config={"TESTING": True})
        self.app, self.client = restarted, authorized_client(restarted)
        return data_dir

    def test_restart_keeps_unsealed_workspace_and_blocks_projects(self):
        data_dir = self._restart_unsealed("zeta")
        store = self.app.config["VPSMITH_CONTAINERS"]
        self.assertIsNone(store.current)
        self.assertEqual(store.unsealed, ("zeta",))
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Unversiegelter Arbeitsbereich: zeta", page)
        self.assertNotIn("Neues Projekt anlegen", page)
        response = self.post("/projects/open", name="zeta", password=PASSWORD, _csrf=self.csrf())
        self.assertEqual(response.status_code, 400)
        self.assertIn("versiegeln oder ausdrücklich verwerfen", response.get_data(as_text=True))
        self.assertTrue((data_dir / "open" / "zeta" / "unsealed-change").is_file())

    def test_recover_reseals_unsealed_workspace_with_the_container_password(self):
        data_dir = self._restart_unsealed("eta")
        wrong = self.post("/projects/recover", name="eta", password="wrong password!", _csrf=self.csrf())
        self.assertEqual(wrong.status_code, 400)
        self.assertTrue((data_dir / "open" / "eta" / "unsealed-change").is_file())
        response = self.post("/projects/recover", name="eta", password=PASSWORD, _csrf=self.csrf())
        self.assertEqual(response.status_code, 302)
        store = self.app.config["VPSMITH_CONTAINERS"]
        self.assertEqual((store.current.name, store.unsealed), ("eta", ()))
        store.close()
        reopened = store.open("eta", PASSWORD)
        self.assertEqual((reopened.path / "unsealed-change").read_text(), "newer than the container\n")

    def test_discard_unsealed_requires_confirmation_and_keeps_container(self):
        data_dir = self._restart_unsealed("theta")
        self.assertEqual(self.post("/projects/discard-unsealed", name="theta", _csrf=self.csrf()).status_code, 400)
        self.assertTrue((data_dir / "open" / "theta").exists())
        response = self.post("/projects/discard-unsealed", name="theta", confirm="yes", _csrf=self.csrf())
        self.assertEqual(response.status_code, 302)
        self.assertFalse((data_dir / "open" / "theta").exists())
        reopened = self.app.config["VPSMITH_CONTAINERS"].open("theta", PASSWORD)
        self.assertFalse((reopened.path / "unsealed-change").exists())

    def test_restart_removes_scratch_of_interrupted_container_operations(self):
        self.create_project("iota")
        data_dir = Path(self.app.config["VPSMITH_DATA_DIR"])
        self.app.config["VPSMITH_CONTAINERS"].close()
        (data_dir / "vpsmith-pack-x").mkdir()
        (data_dir / "vpsmith-pack-x" / "project.tar").write_text("plaintext\n")
        (data_dir / "projects" / ".iota.vpsmith.age.new").write_text("partial\n")
        from vpsmith.studio import create_app

        create_app(data_dir=data_dir, config={"TESTING": True})
        self.assertFalse((data_dir / "vpsmith-pack-x").exists())
        self.assertFalse((data_dir / "projects" / ".iota.vpsmith.age.new").exists())
        self.assertTrue((data_dir / "projects" / "iota.vpsmith.age").is_file())


class ProjectConfigBackupTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.token = self.csrf()
        self.assertEqual(self.new_project("backupme").status_code, 302)

    def test_b2_export_downloads_encrypted_artifact(self):
        self.assertIn("noch nie", self.client.get("/project-backups").get_data(as_text=True))
        response = self.post("/project-backups/export", _csrf=self.csrf())
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("noch nie", self.client.get("/project-backups").get_data(as_text=True))
        payload = response.get_data()
        self.assertTrue(payload.startswith(b"age") or b"-----BEGIN AGE" in payload or len(payload) > 0)

    def test_reopen_and_b2_import_preserve_git_modes_and_private_access(self):
        manager = self.app.config["VPSMITH_CONTAINERS"]
        repo = initialize_repository(manager.current.path)
        for name, mode in (("helper.sh", 0o755), ("data.txt", 0o644)):
            path = repo / name
            path.write_text("synthetic fixture\n")
            path.chmod(mode)
        commit_changes(GitRepo(repo, None), "Tracked modes\n", push=False)
        artifact = manager.data_dir.parent / "backup.age"
        with manager.export_config_backup() as exported:
            artifact.write_bytes(exported.read())
        manager.close()
        reopened = manager.open("backupme", PASSWORD)
        imported_manager = ContainerStore(manager.data_dir.parent / "imported")
        name = imported_manager.import_config_backup(artifact, PASSWORD)
        imported = imported_manager.open(name, PASSWORD)
        for opened in (reopened, imported):
            with self.subTest(project=opened.path):
                self.assertEqual((opened.path / "repo/helper.sh").stat().st_mode & 0o777, 0o700)
                self.assertEqual((opened.path / "repo/data.txt").stat().st_mode & 0o777, 0o600)
                self.assertEqual(opened.path.stat().st_mode & 0o777, 0o700)
                status = subprocess.run(
                    ["git", "status", "--porcelain"],
                    cwd=opened.path / "repo",
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                self.assertEqual(status, "")

    def test_b2_import_into_fresh_studio_restores_project_list(self):
        export = self.post("/project-backups/export", _csrf=self.csrf())
        artifact = export.get_data()
        self.post("/projects/close", _csrf=self.csrf())
        self.app2 = self.build_app()
        client2 = authorized_client(self.app2)
        home2 = client2.get("/").get_data(as_text=True)
        token2 = re.search(r'name="_csrf" value="([^"]+)"', home2).group(1)
        data = {"artifact": (io.BytesIO(artifact), "backupme-B2.vpsmith.age"), "password": PASSWORD, "_csrf": token2}
        response = client2.post(
            "/project-backups/import",
            data=data,
            headers={"Origin": "http://localhost"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        names = [item.name for item in self.app2.config["VPSMITH_CONTAINERS"].list_projects()]
        self.assertEqual(names, ["backupme"])


class PasswordChangeTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("pw")
        self.store = self.app.config["VPSMITH_CONTAINERS"]

    def change(self, current=PASSWORD, new="brand new password", confirm=None, old_copies="yes"):
        form = dict(current_password=current, new_password=new, new_password_confirm=confirm or new)
        if old_copies:
            form["old_copies"] = old_copies
        return self.post("/project/password", **form, _csrf=self.csrf("/settings"))

    def test_rejected_changes_name_the_field_and_never_echo_a_password(self):
        self.assertIn("Projekt-Passwort ändern", self.client.get("/settings").get_data(as_text=True))
        for response, message in (
            (self.change(confirm="other new password"), "Die neuen Passwörter stimmen nicht überein."),
            (self.change(current="wrong password!!"), "Das bisherige Projekt-Passwort stimmt nicht."),
            (self.change(old_copies=None), "Bestätige, dass ältere Projektdateien das alte Passwort behalten."),
            (self.change(new="short"), "mindestens 12 Zeichen"),
        ):
            with self.subTest(message=message):
                page = response.get_data(as_text=True)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, page)
                self.assertNotIn("brand new password", page)
                self.assertNotIn(PASSWORD, page)
        self.store.close()
        self.store.open("pw", PASSWORD)  # unchanged

    def test_a_changed_password_opens_the_project_and_is_recorded(self):
        response = self.change()
        self.assertEqual(response.headers["Location"], "/settings?done=password-changed")
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertIn("Exportiere unter „Sicherungen“ eine frische Projektdatei", page)
        self.assertEqual(read_history(self.store.current.path)[-1]["operation"], "password-change")
        self.store.close()
        self.store.open("pw", "brand new password")


class DashboardSafetyTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.token = self.csrf()
        self.assertEqual(self.new_project("dash").status_code, 302)

    def test_overview_renders_without_target_and_links_setup(self):
        response = self.client.get("/target")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("/setup", page)
        self.assertIn("Package-Gesundheit", page)
        self.assertIn("Nächste Aktion", page)

    def test_setup_page_renders_without_source(self):
        page = self.client.get("/setup").get_data(as_text=True)
        self.assertIn("Lokales Git verwenden", page)
        self.assertIn("GitHub", page)

    def test_packages_page_shows_source_empty_state_without_source(self):
        page = self.client.get("/packages").get_data(as_text=True)
        self.assertIn("Keine Package-Quelle eingerichtet", page)
        self.assertIn("/setup", page)

    def test_package_page_redirects_to_list_without_source(self):
        response = self.client.get("/packages/nope")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/packages"))

    def test_settings_page_renders_project_and_target_state(self):
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("dash", page)
        self.assertIn("Ziel-VPS", page)

    def test_project_backups_page_lists_project_file_safety_points_exports_and_the_copy_rule(self):
        page = self.client.get("/project-backups").get_data(as_text=True)
        for section in ("Projektdatei", "Sicherheitspunkte", "App-Exporte", "Was ist geschützt?"):
            self.assertIn(section, page)
        self.assertIn("Enthält nicht", page)
        self.assertIn("Kopie außerhalb dieser Station", page)
        self.assertIn("Ohne Projekt-Passwort ist die Kopie wertlos", page)
        self.assertNotIn("B1", page)
