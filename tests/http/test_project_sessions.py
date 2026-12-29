import re
import threading
from dataclasses import replace
from unittest import mock

from flask import render_template
from support import StudioTestBase, authorized_client

from vpsmith.platform import migrations
from vpsmith.platform.gitsync import GitRepo, head_commit
from vpsmith.platform.model import PackageRef, TargetState
from vpsmith.platform.operations import OperationStreamError
from vpsmith.platform.releases import ReleaseSource, create_release
from vpsmith.platform.workflows import Outcome
from vpsmith.platform.workspace import Workspace

PASSWORD = "synthetic project password"


class ProjectSessionTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.store = self.app.config["VPSMITH_CONTAINERS"]
        self.registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]
        self.create_project("alpha")

    def create_project(self, name):
        response = self.post(
            "/projects/new",
            name=name,
            password=PASSWORD,
            password_confirm=PASSWORD,
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.post("/project/local", _csrf=self.csrf()).status_code, 302)
        self.assertEqual(
            self.post("/packages/create", package_id="demo-core", kind="core", _csrf=self.csrf()).status_code, 302
        )
        opened = self.store.current
        ws = Workspace(opened.path, opened.backups)
        package, tag = create_release(ReleaseSource(GitRepo(ws.repo, None), remote=False), "demo-core")
        ws.save(
            replace(
                ws.state,
                target=TargetState(
                    host=f"{name}.example",
                    bootstrap_complete=True,
                    core=PackageRef(package.id, package.version, tag),
                ),
            )
        )

    def start_operation(self):
        def run(ws, package, operation, emit):
            emit("alpha private diagnostic one\n")
            emit("alpha private diagnostic two\n")
            return Outcome("failed", package_id=package.id, retry_action=f"/target/{package.id}/{operation}")

        with mock.patch("vpsmith.studio.routes_target.workflows.direct_operation", side_effect=run):
            response = self.post("/target/demo-core/restart", _csrf=self.csrf())
            identifier = self.events_of(response).split("/")[2]
            operation = self.registry.get(identifier)
            with operation.condition:
                self.assertTrue(operation.condition.wait_for(lambda: operation.status != "running", timeout=5))
        return operation

    def assert_operation_unavailable(self, operation):
        for suffix in ("", "/result", "/events"):
            with self.subTest(suffix=suffix):
                response = self.client.get(f"/operations/{operation.id}{suffix}")
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("alpha private diagnostic", response.text)
                self.assertNotIn('action="/target/demo-core/restart"', response.text)

    def test_stale_forms_cannot_save_stop_or_close_another_project(self):
        old_token = self.csrf("/packages/demo-core/edit")
        self.create_project("beta")
        opened = self.store.current
        path = opened.path / "repo/packages/demo-core/ansible/apply.yml"
        content, commit = path.read_bytes(), head_commit(GitRepo(opened.path / "repo", None))
        with mock.patch("vpsmith.studio.routes_target.workflows.direct_operation") as target:
            for route, values in (
                ("/editor/demo-core/ansible/apply.yml", {"content": "alpha edits", "format": "json"}),
                ("/target/demo-core/stop", {}),
                ("/projects/close", {}),
            ):
                with self.subTest(route=route):
                    response = self.post(route, _csrf=old_token, **values)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("Lade die Seite neu", response.json["error"] if response.is_json else response.text)
                    if values.get("format") == "json":
                        self.assertFalse(response.json.get("saved"))
            target.assert_not_called()
        self.assertEqual(self.store.current, opened)
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(head_commit(GitRepo(opened.path / "repo", None)), commit)
        response = self.post(
            "/editor/demo-core/ansible/apply.yml", content="# beta edits\n", format="json", _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("commit", response.json)
        self.assertEqual(path.read_text(), "# beta edits\n")

    def test_reopening_the_same_project_invalidates_its_old_forms(self):
        old_token = self.csrf()
        self.assertEqual(self.post("/projects/close", _csrf=old_token).status_code, 302)
        self.assertEqual(
            self.post("/projects/open", name="alpha", password=PASSWORD, _csrf=self.csrf()).status_code, 302
        )
        self.assertNotEqual(old_token, self.csrf())
        self.assertEqual(self.post("/projects/close", _csrf=old_token).status_code, 400)
        self.assertEqual(self.store.current.name, "alpha")

    def test_opening_a_project_of_an_older_format_upgrades_it_and_says_so(self):
        token = self.csrf()
        state = self.store.current.path / "state.json"
        state.write_text(state.read_text().replace('"schema":4', '"schema":1'))  # as an older version sealed it
        self.assertEqual(self.post("/projects/close", _csrf=token).status_code, 302)

        def step(workspace):
            path = workspace / "state.json"
            path.write_text(path.read_text().replace('"schema":1', '"schema":2'))

        with mock.patch.dict(migrations.PROJECT_STEPS, {1: step}):
            response = self.post("/projects/open", name="alpha", password=PASSWORD, _csrf=self.csrf())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("?done=migrated"))
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertIn("Das Projekt nutzt jetzt ein neueres Datenformat.", page)
        self.assertNotIn("done=migrated", self.post("/projects/close", _csrf=self.csrf()).headers["Location"])

    def test_editor_render_keeps_its_original_session_token_during_a_switch(self):
        self.create_project("beta")
        self.assertEqual(
            self.post("/projects/open", name="alpha", password=PASSWORD, _csrf=self.csrf()).status_code, 302
        )
        old_token = self.csrf()

        def switch_before_render(*args, **kwargs):
            # The view has read alpha's editor content; another request switches before rendering.
            self.store.open("beta", PASSWORD)
            return render_template(*args, **kwargs)

        with mock.patch("vpsmith.studio.routes_packages.render_template", side_effect=switch_before_render):
            response = self.client.get("/packages/demo-core/edit")
        self.assertEqual(response.status_code, 200)
        rendered_token = re.search(r'name="_csrf" value="([^"]+)"', response.text)[1]
        self.assertEqual(rendered_token, old_token)
        self.assertNotEqual(rendered_token, self.csrf())
        self.assertEqual(
            self.post("/editor/demo-core/module.yaml", content="alpha edits", _csrf=rendered_token).status_code, 400
        )

    def test_queued_form_rechecks_the_session_after_acquiring_the_project_lock(self):
        entered, finished = threading.Event(), threading.Event()
        token, result = self.csrf(), {}
        # This hook comes after `RequestGuard`. Then the request goes to its serialized view.
        self.app.before_request_funcs[None].append(lambda: entered.set())

        def submit():
            with authorized_client(self.app) as client:
                result["response"] = client.post(
                    "/projects/close", data={"_csrf": token}, headers={"Origin": "http://localhost"}
                )
            finished.set()

        with self.store.request_lock():
            thread = threading.Thread(target=submit)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(finished.wait(0.05))
                self.store.open("alpha", PASSWORD)
            finally:
                self.app.before_request_funcs[None].pop()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["response"].status_code, 400)
        self.assertEqual(self.store.current.name, "alpha")

    def test_close_revokes_operation_pages_replay_and_an_existing_stream(self):
        operation = self.start_operation()
        self.assertEqual(operation.session_id, self.store.current.session_id)
        self.assertEqual(self.client.get(f"/operations/{operation.id}/result").status_code, 200)
        stream = self.client.get(f"/operations/{operation.id}/events", buffered=False)
        chunks = iter(stream.response)
        self.assertIn(b"alpha private diagnostic one", next(chunks))
        self.assertEqual(self.post("/projects/close", _csrf=self.csrf()).status_code, 302)
        self.assertEqual(b"".join(chunks), b"")
        stream.close()
        self.assertEqual(operation.output.size, 0)
        self.assertIsNone(operation.result)
        with self.assertRaises(OperationStreamError):
            self.registry.get(operation.id)
        self.assert_operation_unavailable(operation)
        self.assertEqual(
            self.post("/projects/open", name="alpha", password=PASSWORD, _csrf=self.csrf()).status_code, 302
        )
        self.assert_operation_unavailable(operation)
        # Persistent logs remain available after unlocking the project again.
        log = self.client.get(f"/logs/{operation.id}")
        self.assertEqual(log.status_code, 200)
        self.assertIn("alpha private diagnostic two", log.text)

    def test_project_switch_discards_old_operation_results(self):
        operation = self.start_operation()
        self.create_project("beta")
        self.assertEqual(operation.output.size, 0)
        self.assertIsNone(operation.result)
        self.assert_operation_unavailable(operation)

    def test_session_check_blocks_retained_operations_even_without_registry_cleanup(self):
        operation = self.start_operation()
        self.store.close()
        self.assert_operation_unavailable(operation)
        self.store.open("alpha", PASSWORD)
        self.assert_operation_unavailable(operation)

    def test_foreign_host_errors_do_not_render_project_context(self):
        operation = self.start_operation()
        token = self.csrf()
        outsider = self.app.test_client()
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                with mock.patch(
                    "vpsmith.studio.shell.Workspace", side_effect=AssertionError("project context accessed")
                ):
                    response = outsider.open("/target", method=method, base_url="http://foreign.example")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.mimetype, "text/plain")
                for private in ("alpha", token, operation.id):
                    self.assertNotIn(private, response.text)
                self.assertEqual(response.headers["X-Frame-Options"], "DENY")
