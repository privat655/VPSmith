import io
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import Absent, StudioTestBase

from vpsmith.platform.gitsync import GitRepo
from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import discover_packages
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.releases import ReleaseSource, create_release
from vpsmith.platform.state import load_state, save_state


def fake_popen(popen, commands, code):
    """A fake `Popen`. It adds each `ansible-playbook` command to `commands`. The exit code of these commands is `code`.

    Other commands go to `popen`.
    """

    def execute(argv, **kwargs):
        if argv[0] != "ansible-playbook":
            return popen(argv, **kwargs)
        commands.append(argv)
        return SimpleNamespace(stdout=io.StringIO("connection checked\n"), wait=lambda: code)

    return execute


class SetupAndSettingsTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.assertEqual(self.new_project("setup").status_code, 302)
        self.project = Path(self.app.config["VPSMITH_DATA_DIR"]) / "open" / "setup"

    def connect_empty_repository(self):
        repo = self.project / "repo"
        response = self.post("/project/local", _csrf=self.csrf())
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return repo

    def discard_target(self):
        """Discard the target with the confirmation. Give the response.

        The response is a redirect. The project has no target.
        """
        response = self.post("/setup/discard-target", confirm="yes", _csrf=self.csrf())
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(load_state(self.project).target)
        return response

    def adopt_core_example(self, repo):
        example = next(
            package for package in discover_packages(self.app.config["VPSMITH_EXAMPLES_DIR"]) if package.kind == "core"
        )
        shutil.copytree(example.path, repo / "packages" / example.id)
        return example

    def test_settings_renders_stations_without_target_and_source(self):
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("Einrichtungsstand", page)
        self.assertIn("Package-Quelle verbinden", page)
        self.assertIn("Nicht eingerichtet", page)

    def test_navigation_keeps_settings_and_adds_setup_progress_until_onboarded(self):
        setup = self.client.get("/setup").get_data(as_text=True)
        self.assertIn('aria-current="page">Einrichtung 0/5</a>', setup)
        self.assertIn('href="/settings" data-label="Einstellungen" >Einstellungen</a>', setup)
        save_state(
            self.project,
            State(
                project_name="setup",
                source=GitSource(kind="local"),
                target=TargetState(
                    host="203.0.113.10",
                    bootstrap_complete=True,
                    core=PackageRef.with_inputs("core-x", "1.0.0", "vpsmith/core-x/1.0.0", {}),
                    apps=(PackageRef.with_inputs("app-y", "1.0.0", "vpsmith/app-y/1.0.0", {}),),
                ),
            ),
        )
        settings = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('aria-current="page">Einstellungen</a>', settings)
        self.assertNotIn("setup-link", settings)

    def test_setup_offers_local_or_existing_github_but_not_github_creation(self):
        self.assert_page(
            "/setup",
            'action="/project/local"',
            "Lokales Git verwenden",
            'action="/project/github"',
            "Bestehendes GitHub-Repo verbinden",
            Absent("Neues privates Repo anlegen"),
            Absent('name="mode"'),
        )

    def test_local_source_initializes_normal_repository_without_origin_or_pat(self):
        repo = self.connect_empty_repository()
        self.assertTrue((repo / ".git").is_dir())
        branch = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        remotes = subprocess.run(
            ["git", "remote"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(branch, "main")
        self.assertEqual(remotes, "")
        self.assertEqual(load_state(self.project).source, GitSource(kind="local"))
        settings = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("Lokales Git", settings)
        self.assertNotIn('action="/project/pat"', settings)
        self.assertNotIn('action="/project/github/reconnect"', settings)

    def test_source_selection_is_single_use_and_github_actions_reject_local(self):
        self.connect_empty_repository()
        github = dict(username="u", repository="r", pat="t")
        for path, form in (
            ("/project/local", {}),
            ("/project/github", github),
            ("/project/pat", dict(pat="t")),
            ("/project/github/reconnect", dict(github, confirm="yes")),
            ("/project/github/status", {}),
            ("/project/sync", {}),
            ("/project/push", {}),
        ):
            self.assertEqual(self.post(path, **form, _csrf=self.csrf()).status_code, 409, path)
        for destination in ("/\\evil.example", "//evil.example", "https://evil.example", "/settings"):
            with self.subTest(next=destination):
                self.assertEqual(self.post("/project/sync", next=destination, _csrf=self.csrf()).status_code, 400)

    def test_setup_offers_core_example_for_empty_repository(self):
        self.connect_empty_repository()

        page = self.client.get("/setup").get_data(as_text=True)

        self.assert_contains(
            page,
            "Core-Package fehlt",
            "Core aus Beispielen übernehmen",
            'href="/packages/adopt/',
            Absent('action="/setup/cloud-init"'),
        )

    def test_setup_links_release_when_core_has_no_release(self):
        repo = self.connect_empty_repository()
        example = self.adopt_core_example(repo)

        with mock.patch("vpsmith.platform.workspace.list_releases", return_value=()):
            page = self.client.get("/setup").get_data(as_text=True)

        self.assertIn("Core-Freigabe fehlt", page)
        self.assertIn('href="/packages/' + example.id + '"', page)
        self.assertNotIn('action="/setup/cloud-init"', page)

    def test_setup_renders_target_form_for_released_core(self):
        repo = self.connect_empty_repository()
        example = self.adopt_core_example(repo)
        create_release(ReleaseSource(GitRepo(repo, None), remote=False), example.id)

        page = self.client.get("/setup").get_data(as_text=True)

        self.assertIn('action="/setup/cloud-init"', page)
        self.assertIn('name="host"', page)
        self.assertIn('name="input_' + example.inputs[0].id + '"', page)

    def test_setup_offers_one_cloud_init_form_from_the_newest_release(self):
        repo = self.connect_empty_repository()
        example = self.adopt_core_example(repo)
        for _ in range(3):  # 1.0.0, then 1.0.1 and 1.0.2
            create_release(ReleaseSource(GitRepo(repo, None), remote=False), example.id)
        # An input only the working tree has: the form shows the inputs of the release Cloud-init comes from.
        manifest = repo / "packages" / example.id / "module.yaml"
        unreleased = "inputs:\n  - id: working_only\n    type: string\n    required: true\n    label: Working only\n"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("inputs:\n", unreleased, 1), encoding="utf-8")

        page = self.client.get("/setup").get_data(as_text=True)

        self.assertEqual(page.count('action="/setup/cloud-init"'), 1)
        self.assertEqual(re.findall(r'name="version" value="([^"]+)"', page), ["1.0.2"])
        self.assert_contains(page, 'name="input_' + example.inputs[0].id + '"', Absent('name="input_working_only"'))

    def test_an_unreadable_core_release_shows_a_notice_instead_of_a_form(self):
        repo = self.connect_empty_repository()
        example = self.adopt_core_example(repo)
        listed = ((example.version, f"vpsmith/{example.id}/{example.version}"),)  # no such tag exists

        with mock.patch("vpsmith.platform.workspace.list_releases", return_value=listed):
            page = self.client.get("/setup").get_data(as_text=True)

        self.assertIn("Core-Freigabe nicht lesbar", page)
        self.assertIn('href="/packages/' + example.id + '"', page)
        self.assertNotIn('action="/setup/cloud-init"', page)

    def test_adopt_target_saves_state_and_shows_public_key(self):
        self.connect_empty_repository()
        response = self.post(
            "/setup/adopt-target", host="203.0.113.10", ssh_port="22", ssh_user="vpsmith", _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        self.assert_page(
            "/setup", "ssh-ed25519", 'action="/target/bootstrap"', "authorized_keys", Absent("Cloud-init-Inhalt")
        )
        self.assertTrue((self.project / "state.json").is_file())
        saved = (self.project / "state.json").read_text()
        self.assert_contains(saved, '"host":"203.0.113.10"', Absent("desired_core"))
        settings = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('method="post" action="/target/host-key-reset/plan"', settings)
        duplicate = self.post("/setup/adopt-target", host="203.0.113.11", _csrf=self.csrf())
        self.assertEqual(duplicate.status_code, 409)

    def test_adopt_target_rejects_invalid_host_at_the_field_and_keeps_values(self):
        self.connect_empty_repository()
        response = self.post("/setup/adopt-target", host="not..valid", ssh_user="ops", _csrf=self.csrf())
        self.assert_response(
            response,
            400,
            "Host/IP ist kein gültiger Hostname",
            'value="not..valid" aria-invalid="true" aria-describedby="adopt-error"',
            "<details open>",
            'name="ssh_user" value="ops"',
        )

    def test_connection_is_correctable_until_bootstrap_succeeds(self):
        self.post("/setup/adopt-target", host="203.0.113.10", _csrf=self.csrf())
        response = self.post(
            "/setup/connection", host="203.0.113.11", ssh_port="2222", ssh_user="ops", _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 302)
        target = load_state(self.project).target
        self.assertEqual((target.host, target.port, target.user), ("203.0.113.11", 2222, "ops"))
        self.assertIn("Verbindung gespeichert", self.client.get(response.headers["Location"]).get_data(as_text=True))
        save_state(self.project, State(project_name="setup", target=replace(target, bootstrap_complete=True)))
        self.assertEqual(self.post("/setup/connection", host="203.0.113.12", _csrf=self.csrf()).status_code, 409)
        self.assertEqual(load_state(self.project).target.host, "203.0.113.11")

    def test_the_existing_vps_path_is_folded_and_names_the_missing_cloud_init(self):
        self.connect_empty_repository()

        page = self.client.get("/setup").get_data(as_text=True)

        summary = page.index("Alternativ: Bestehenden VPS übernehmen (ohne Cloud-init)")
        self.assertNotIn("open", page[page.rindex("<details", 0, summary) : summary])
        self.assertLess(page.index('action="/setup/adopt-target"'), page.index("</details>", summary))

    def test_a_target_chosen_by_mistake_is_discarded_back_to_step_two(self):
        self.connect_empty_repository()
        self.post("/setup/adopt-target", host="203.0.113.10", _csrf=self.csrf())
        page = self.client.get("/setup").get_data(as_text=True)
        self.assertIn("Auf diesem Weg erzeugt Studio keine Cloud-init.", page)
        self.assertIn('action="/setup/discard-target"', page)

        unconfirmed = self.post("/setup/discard-target", _csrf=self.csrf())
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertIn("<details open>", unconfirmed.get_data(as_text=True))
        self.assertIsNotNone(load_state(self.project).target)

        response = self.discard_target()
        self.assertTrue((self.project / "ssh" / "id_ed25519").is_file())
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertIn("Ziel verworfen.", page)
        self.assertIn('action="/setup/adopt-target"', page)
        entry = read_history(self.project)[-1]
        self.assertEqual(entry["operation"], "discard-target")
        self.assertIn("vpsmith@203.0.113.10:22", (self.project / entry["log_path"]).read_text(encoding="utf-8"))

    def test_discarding_a_cloud_init_target_deletes_its_cloud_init(self):
        repo = self.connect_empty_repository()
        package, tag = create_release(
            ReleaseSource(GitRepo(repo, None), remote=False), self.adopt_core_example(repo).id
        )
        target = TargetState(host="203.0.113.10", desired_core=PackageRef(package.id, package.version, tag))
        save_state(self.project, replace(load_state(self.project), target=target))
        (self.project / "cloud-init.user.yaml").write_text("#cloud-config\n", encoding="utf-8")
        page = self.client.get("/setup").get_data(as_text=True)
        self.assertIn("die Core-Wahl mit ihren Eingaben und die Cloud-init", page)
        self.assertNotIn("Auf diesem Weg erzeugt Studio keine Cloud-init.", page)

        self.discard_target()

        self.assertFalse((self.project / "cloud-init.user.yaml").exists())
        self.assertIn('action="/setup/cloud-init"', self.client.get("/setup").get_data(as_text=True))
        log = (self.project / read_history(self.project)[-1]["log_path"]).read_text(encoding="utf-8")
        self.assertIn(f"die Cloud-init aus {package.id} {package.version}", log)

    def test_a_bootstrapped_or_rebuilt_target_is_never_discarded(self):
        core = PackageRef("core-a", "1.0.0", "vpsmith/core-a/1.0.0")
        for target in (
            TargetState(host="203.0.113.10", bootstrap_complete=True),
            TargetState("203.0.113.10", core=core),
        ):
            with self.subTest(target=target):
                save_state(self.project, State(project_name="setup", source=GitSource(kind="local"), target=target))
                self.assertNotIn('action="/setup/discard-target"', self.client.get("/setup").get_data(as_text=True))
                response = self.post("/setup/discard-target", confirm="yes", _csrf=self.csrf())
                self.assertEqual(response.status_code, 409)
                self.assertEqual(load_state(self.project).target, target)

    def test_the_ssh_port_warning_follows_the_rendered_cloud_init(self):
        def setup_page(port, cloud_init):
            target = TargetState(host="203.0.113.10", port=port)
            save_state(self.project, State(project_name="setup", source=GitSource(kind="local"), target=target))
            (self.project / "cloud-init.user.yaml").write_text(cloud_init, encoding="utf-8")
            return self.client.get("/setup").get_data(as_text=True)

        firewall = "#cloud-config\nruncmd:\n  - [ufw, allow, 22/tcp]\n"
        self.assertNotIn("nennt SSH-Port", setup_page(22, firewall))
        self.assertIn("Die Cloud-init nennt SSH-Port 2222 nicht.", setup_page(2222, firewall))
        self.assertNotIn("nennt SSH-Port", setup_page(2222, firewall.replace("22/tcp", "2222/tcp")))

    def test_connection_test_runs_in_worker_and_reports_executor_result(self):
        save_state(self.project, State(project_name="setup", target=TargetState(host="203.0.113.10")))
        csrf = self.csrf()
        original = subprocess.Popen
        for code, expected in ((0, "success"), (4, "failed")):
            with self.subTest(exit_code=code):
                commands = []
                with mock.patch("subprocess.Popen", side_effect=fake_popen(original, commands, code)):
                    output = self.events(self.post("/target/test", _csrf=csrf))
                self.assertIn(f'"status": "{expected}"', output)
                self.assertEqual(len(commands), 1)
                self.assertIn(str(self.project / "ssh/id_ed25519"), commands[0])

    def test_public_key_download_is_read_only(self):
        self.assertEqual(self.client.get("/setup/downloads?type=public-key").status_code, 404)
        self.assertFalse((self.project / "ssh").exists())
        self.post("/setup/adopt-target", host="203.0.113.10", ssh_port="22", ssh_user="vpsmith", _csrf=self.csrf())
        response = self.client.get("/setup/downloads?type=public-key")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ssh-ed25519", response.get_data(as_text=True))

    def test_cloud_init_download_requires_generated_file(self):
        response = self.client.get("/setup/downloads?type=cloud-init")
        self.assertEqual(response.status_code, 404)

    def test_pat_replacement_without_repository_fails_cleanly(self):
        response = self.post("/project/pat", pat="x", _csrf=self.csrf())
        self.assertEqual(response.status_code, 409)

    def test_reconnect_requires_confirmation(self):
        response = self.post("/project/github/reconnect", username="u", repository="r", pat="t", _csrf=self.csrf())
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    import unittest

    unittest.main()
