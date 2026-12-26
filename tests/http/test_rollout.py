"""The review of a draft: one confirmation makes the version and installs it, with the checks of each part."""

import io
import json
import re
import subprocess
import threading
from types import SimpleNamespace
from unittest import mock

from package_support import WITH_DATA, WITH_INPUT, PackageTestBase, git, release_ref
from support import Absent, plan_token

from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.operations import Shown
from vpsmith.platform.state import load_state

RELEASE_FORM = re.compile(r'id="release-form">.*?name="plan_token" value="([^"]+)"', re.S)


class RolloutTests(PackageTestBase):
    def setUp(self):
        super().setUp()
        self.fail = False
        self.tag_release("1.0.0", "release", manifest=WITH_INPUT.format(version="1.0.0"))
        self.install("1.0.0", applied=("1.0.0",), values={"greeting": "hello"})
        (self.repo / "packages/demo-app/ansible/apply.yml").write_text("---\n- name: changed\n")
        self.commit("change")
        self.playbooks = []
        popen = subprocess.Popen

        def execute(argv, **kwargs):
            if argv[0] != "ansible-playbook":
                return popen(argv, **kwargs)
            self.playbooks.append(argv[-1].rsplit("/", 1)[1])
            return SimpleNamespace(stdout=io.StringIO("ok: [managed]\n"), wait=lambda: 2 if self.fail else 0)

        self.enterContext(mock.patch("subprocess.Popen", side_effect=execute))

    def review(self, **form):
        """The review of the draft, opened from the button of the overview."""
        response = self.post_form("/project/release/demo-app/plan", **form)
        self.assertEqual(response.status_code, 200, response.text)
        return response.text

    def confirm(self, page):
        return self.post_form("/target/confirm", plan_token=plan_token(page), confirmed="yes")

    def versions(self):
        return git("tag", "--list", "vpsmith/demo-app/*", cwd=self.repo).stdout.split()

    def installed(self):
        return load_state(self.project).target.apps[0]

    def test_one_confirmation_makes_the_version_and_installs_it_with_the_saved_values(self):
        self.assert_page("/target", "Änderung ansehen", 'action="/project/release/demo-app/plan"')
        page = self.review()
        self.assert_contains(
            page,
            "Demo auf 1.0.1 aktualisieren",
            "<strong>1 Datei geändert</strong>",
            "1.0.0 → 1.0.1",
            "+- name: changed",
            "Version 1.0.1 anlegen",
            "1.0.1 installieren",
            "Nur Version anlegen",
        )
        self.assertEqual(self.versions(), ["vpsmith/demo-app/1.0.0"])  # the review makes nothing
        events = self.events(self.confirm(page))
        self.assert_contains(events, "vpsmith: step install", "vpsmith: step check", '"status": "success"')
        self.assertEqual(self.playbooks, ["apply.yml", "validate.yml"])
        self.assertEqual((self.installed().version, self.installed().input_values), ("1.0.1", {"greeting": "hello"}))
        operations = [entry["operation"] for entry in read_history(self.project)[-4:]]
        self.assertEqual(operations, ["release", "apply", "validate", "apply"])  # the same entries as before

    def test_only_the_version_leaves_the_server_alone(self):
        token = RELEASE_FORM.search(self.review())[1]
        response = self.post_form("/project/release/confirm", plan_token=token, confirmed="yes")
        self.assertEqual(response.status_code, 302, response.text)
        self.assertIn("vpsmith/demo-app/1.0.1", self.versions())
        self.assertEqual((self.installed().version, self.playbooks), ("1.0.0", []))
        self.assert_page("/target", "Auf 1.0.1 aktualisieren")

    def test_a_change_after_the_review_makes_no_version_and_installs_nothing(self):
        for change in ("commit", "dirty", "state"):
            with self.subTest(change=change):
                page = self.review()
                path = self.repo / "packages/demo-app/ansible/validate.yml"
                if change == "state":
                    self.install("1.0.0", applied=(), values={"greeting": "other"})
                else:
                    path.write_text(path.read_text() + "# later\n")
                if change == "commit":
                    self.commit("later")
                self.assertIn(self.confirm(page).status_code, {400, 409})
                self.assertEqual((self.versions(), self.playbooks), (["vpsmith/demo-app/1.0.0"], []))
                git("checkout", "--", ".", cwd=self.repo)

    def test_an_unconfirmed_rollout_makes_no_version(self):
        response = self.post_form("/target/confirm", plan_token=plan_token(self.review()))
        self.assertEqual((response.status_code, len(self.versions())), (400, 1))

    def test_a_version_that_cannot_be_made_starts_nothing(self):
        page = self.review()
        with mock.patch("vpsmith.studio.drafts.create_release", side_effect=PackageError("push rejected")):
            response = self.confirm(page)
        self.assert_response(response, 400, "push rejected")
        self.assertEqual(self.playbooks, [])

    def test_a_failed_install_keeps_the_version_and_the_overview_says_so(self):
        self.fail = True
        self.assertIn('"status": "failed"', self.events(self.confirm(self.review())))
        self.assertEqual((self.installed().version, len(self.versions())), ("1.0.0", 2))
        for path in ("/target", "/packages/demo-app"):
            self.assert_page(path, "Auf 1.0.1 aktualisieren", "Installation von 1.0.1 fehlgeschlagen, heute um")

    def test_a_second_try_keeps_the_version_and_the_values_of_the_failed_install(self):
        self.fail = True
        started = self.confirm(self.review(form_name="apply", input_greeting="bye"))
        self.assertIn('"status": "failed"', self.events(started))
        self.fail = False
        result = self.client.get(started.headers["Location"] + "/result").text
        form = result.split('action="/target/demo-app/plan/apply"')[1].split("</form>")[0]
        fields = dict(re.findall(r'name="(?!_csrf)([^"]+)" value="([^"]*)"', form))
        self.assertEqual(fields, {"version": "1.0.1", "form_name": "apply", "input_greeting": "bye"})
        page = self.post_form("/target/demo-app/plan/apply", **fields)
        self.events(self.confirm(page.text))
        self.assertEqual((self.installed().version, self.installed().input_values), ("1.0.1", {"greeting": "bye"}))

    def test_rejected_values_of_a_review_go_back_to_the_form_they_came_from(self):
        values = {"version": "1.0.0", "form_name": "configure"}
        page = self.post_form("/target/demo-app/plan/apply", **values, input_greeting="bye").text
        self.assertIn('name="form_name" value="configure"', page)
        rejected = self.post_form("/target/demo-app/plan/apply", **values, input_greeting="")
        self.assert_response(rejected, 400, 'id="configure-error"', "Bitte ausfüllen: greeting")

    def test_a_draft_that_studio_cannot_read_offers_no_version(self):
        self.tag_release("1.0.1", "release", manifest=WITH_INPUT.format(version="1.0.1"))
        (self.repo / "packages/demo-app/module.yaml").write_text("schema: [\n")
        self.commit("broken")
        for path in ("/target", "/packages", "/packages/demo-app"):
            with self.subTest(path=path):
                self.assert_page(
                    path,
                    '<li class="bad"><span>Entwurf</span><strong>nicht lesbar</strong>',
                    "Auf 1.0.1 aktualisieren",  # this version does not need the draft
                    Absent('action="/project/release/demo-app/plan"'),
                )

    def test_changed_values_give_a_new_review(self):
        page = self.review(form_name="apply", input_greeting="bye")
        self.assert_contains(page, "<strong>greeting</strong><span>hello → bye</span>", 'value="bye"')
        self.events(self.confirm(page))
        self.assertEqual(self.installed().input_values, {"greeting": "bye"})

    def test_a_new_required_input_leads_to_the_form(self):
        manifest = WITH_INPUT.format(version="1.0.0").replace(
            "inputs:", "inputs:\n  - id: domain\n    type: string\n    required: true"
        )
        self.write_package(manifest=manifest)
        self.commit("new input")
        response = self.post_form("/project/release/demo-app/plan")
        self.assert_response(response, 400, "Bitte ausfüllen: domain", "Neue Angaben", 'name="input_domain"')

    def test_data_is_backed_up_between_the_version_and_the_install(self):
        self.write_package(manifest=WITH_DATA.format(version="1.0.0"))
        self.commit("data")
        with mock.patch("vpsmith.platform.lifecycle.check_installed_paths"):  # core-x is only a reference here
            page = self.review()
        steps = [page.index(text) for text in ("Version 1.0.1 anlegen", "Daten sichern", "1.0.1 installieren</span>")]
        self.assertEqual(steps, sorted(steps))

    def test_the_first_install_takes_the_values_of_the_package_page(self):
        self.save_target(host="203.0.113.5", bootstrap_complete=True, core=release_ref("core-x"))
        self.assert_page("/target", 'href="/packages/demo-app#install">Installieren</a>')
        self.assert_page("/packages/demo-app", 'action="/project/release/demo-app/plan"', 'name="input_greeting"')
        self.assert_contains(self.review(), "Demo 1.0.1 anlegen", Absent("/target/confirm"))  # no values yet
        page = self.review(form_name="apply", input_greeting="hi")
        self.assertIn("Demo 1.0.1 installieren", page)
        self.events(self.confirm(page))
        self.assertEqual((self.installed().version, self.installed().input_values), ("1.0.1", {"greeting": "hi"}))

    def test_a_draft_without_a_change_goes_back_to_the_package(self):
        self.tag_head("1.0.1")
        response = self.post_form("/project/release/demo-app/plan")
        self.assert_redirect(response, "/packages/demo-app?done=unchanged")

    def test_the_live_view_shows_the_steps_and_the_time_since_the_start(self):
        started, release = threading.Event(), threading.Event()

        def task(_emit, _id):
            started.set()
            release.wait(5)
            return SimpleNamespace(status="success")

        registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]
        session_id = self.app.config["VPSMITH_CONTAINERS"].current.session_id
        operation = registry.start("run", task, session_id=session_id, shown=Shown(("release", "install"), "Demo", "2"))
        try:
            started.wait(5)
            operation.started_at -= 65
            self.assert_page(
                f"/operations/{operation.id}",
                '<li data-step="release"><span>Version 2 anlegen</span>',
                '<li data-step="install"><span>2 installieren</span>',
                "Date.now() - 65 * 1000",
            )
        finally:
            release.set()
            list(registry.events(operation.id))


class CoreSetupTests(PackageTestBase):
    def test_the_setup_takes_the_core_example_and_makes_its_first_version(self):
        self.assert_page("/setup", 'action="/setup/core"', "Womit soll dein Server laufen?")
        response = self.post_form("/setup/core", package_id="core-ubuntu26-podman")
        self.assert_redirect(response, "/setup?done=core-ready")
        self.assert_page("/setup", "Welchen Server willst du anlegen?", 'action="/setup/cloud-init"')
        tags = git("tag", "--list", "vpsmith/core-ubuntu26-podman/*", cwd=self.repo).stdout.split()
        self.assertEqual(tags, ["vpsmith/core-ubuntu26-podman/1.0.0"])
        self.assertEqual(git("status", "--porcelain", cwd=self.repo).stdout, "")

    def test_the_first_version_of_an_own_core_goes_back_to_the_setup(self):
        self.post_form("/packages/create", package_id="my-core", kind="core")
        self.assert_page("/setup", "Dem Core fehlt noch eine Version", 'action="/project/release/my-core/plan"')
        token = plan_token(self.post_form("/project/release/my-core/plan").text)
        confirmed = self.post_form("/project/release/confirm", plan_token=token, confirmed="yes")
        self.assert_redirect(confirmed, "/setup?done=released&version=0.1.0")

    def test_values_that_the_core_refuses_make_no_cloud_init(self):
        self.post_form("/setup/core", package_id="core-ubuntu26-podman")
        values = {
            "base_domain": "example.org",
            "authelia_admin_user": "tester",
            "authelia_admin_email": "a@example.org",
        }

        def configure(host="203.0.113.5", **changes):
            entered = {f"input_{name}": value for name, value in {**values, **changes}.items()}
            return self.post_form(
                "/setup/cloud-init", core_id="core-ubuntu26-podman", version="1.0.0", host=host, **entered
            )

        for name, value in (
            ("base_domain", "https://Wrong Domain"),
            ("authelia_admin_user", "Not A User"),
            ("authelia_admin_email", "nobody"),
        ):
            with self.subTest(name=name):
                refused = configure(**{name: value})
                self.assert_response(refused, 400, "Ungültiger Wert: ", f'name="input_{name}" value="{value}"')
                self.assertIn('aria-invalid="true"', refused.text)
        self.assertIsNone(load_state(self.project).target)
        self.assert_redirect(configure(), "/setup")
        self.assert_page("/setup", "A-Records für deine Domains auf 203.0.113.5", Absent("und deine Domains"))
        self.post_form("/setup/discard-target", confirm="yes")
        self.assert_redirect(configure(host="vps.example.org"), "/setup")
        self.assert_page("/setup", "A-Records für vps.example.org und deine Domains")

    def test_only_a_core_example_can_be_taken(self):
        for package_id in ("n8n-podman", "unknown", ""):
            self.assertEqual(self.post_form("/setup/core", package_id=package_id).status_code, 400)


class StepLineTests(PackageTestBase):
    def test_the_stream_has_one_line_for_each_step(self):
        self.tag_release("1.0.0", "release")
        self.save_target(host="203.0.113.5", bootstrap_complete=True, core=release_ref("core-x"))
        run = SimpleNamespace(returncode=0, stdout="")
        page = self.post_form("/target/demo-app/plan/apply", version="1.0.0", form_name="apply").text
        with mock.patch("vpsmith.platform.runner.run_playbook", return_value=run):
            events = self.events(self.post_form("/target/confirm", plan_token=plan_token(page), confirmed="yes"))
        lines = [json.loads(line[6:]).get("text") for line in events.splitlines() if line.startswith("data: ")]
        self.assertEqual(
            [line for line in lines if line and "step" in line], ["vpsmith: step install\n", "vpsmith: step check\n"]
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
