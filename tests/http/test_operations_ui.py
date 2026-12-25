import json
import threading
from pathlib import Path
from types import SimpleNamespace

from support import Absent, StudioTestBase


def write_history(project: Path, entries):
    directory = project / "history"
    directory.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(entry, sort_keys=True) + "\n" for entry in entries)
    (directory / "operations.jsonl").write_text(lines, encoding="utf-8")


def entry(package_id, operation="validate", status="success", duration=3.2):
    return {
        "operation_id": "a" * 32,
        "operation": operation,
        "package_id": package_id,
        "package_version": "1.0.0",
        "status": status,
        "exit_code": 0 if status == "success" else 1,
        "log_path": "logs/x.log",
        "error": None,
        "finished_at": "2026-08-31T10:00:00+00:00",
        "duration_seconds": duration,
    }


def finish_operation(registry, operation_id, result, status="success"):
    operation = registry.get(operation_id)
    operation.status = status
    operation.result = result
    return operation


def outcome(**fields):
    from vpsmith.platform.workflows import Outcome

    return Outcome(**{"status": "success", "package_id": "demo-app", "operation_id": "b" * 32, **fields})


class OperationResultTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("ops")
        self.registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]

    def result_page(self, result, status="success", title="Prüfen demo-app"):
        operation = self.registry.start(
            title, lambda emit, _id: None, session_id=self.app.config["VPSMITH_CONTAINERS"].current.session_id
        )
        finish_operation(self.registry, operation.id, result, status=status)
        return self.client.get(f"/operations/{operation.id}/result").get_data(as_text=True)

    def test_result_page_renders_success_with_links(self):
        page = self.result_page(outcome(operation="validate", exit_code=0, snapshot=True))
        self.assert_contains(
            page,
            "Erfolgreich",
            f"/logs/{'b' * 32}",
            'href="/packages/demo-app"',
            "Sicherungen",
            Absent("Erneut ausführen"),
        )

    def test_partial_apply_states_the_applied_version_and_offers_validation(self):
        page = self.result_page(
            outcome(status="failed", operation="apply", version="1.0.1", exit_code=2, partial=True, error="fatal: x"),
            status="failed",
            title="Anwenden demo-app",
        )
        self.assert_contains(
            page,
            "Teilweise: angewendet, Prüfung fehlgeschlagen",
            "demo-app 1.0.1 wurde angewendet, die Prüfung schlug fehl.",
            'action="/target/demo-app/validate"',
            "Prüfung wiederholen",
            "Ursache: fatal: x",
        )

    def test_a_kept_safety_point_of_a_package_that_does_not_run_again_is_partial(self):
        error = "demo-app 1.0.0 bestand die Prüfung nach dem Sicherheitspunkt nicht; der Sicherheitspunkt bleibt."
        page = self.result_page(
            outcome(status="failed", operation="snapshot", partial=True, snapshot=True, error=error),
            status="failed",
            title="Sicherheitspunkt demo-app",
        )
        self.assert_contains(
            page,
            "Teilweise: gesichert, Neustart oder Prüfung fehlgeschlagen",
            Absent("angewendet, Prüfung fehlgeschlagen"),
            "Der Sicherheitspunkt von demo-app ist erstellt",
            'action="/target/demo-app/validate"',
            'href="/project-backups"',
        )
        page = self.result_page(
            outcome(status="failed", operation="snapshot-all", package_id=None, partial=True, snapshot=True),
            status="failed",
            title="Alle sichern",
        )
        self.assert_contains(page, "Die Sicherheitspunkte sind erstellt", 'action="/target/validate-all"')

    def install_demo_app(self):
        from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
        from vpsmith.platform.state import save_state

        project = Path(self.app.config["VPSMITH_DATA_DIR"]) / "open" / "ops"
        installed = PackageRef.with_inputs("demo-app", "1.0.0", "vpsmith/demo-app/1.0.0", {})
        core = PackageRef.with_inputs("core-x", "1.0.0", "vpsmith/core-x/1.0.0", {})
        target = TargetState(host="203.0.113.10", bootstrap_complete=True, core=core, apps=(installed,))
        save_state(project, State(project_name="ops", source=GitSource(kind="local"), target=target))

    def test_a_failed_update_says_what_studio_keeps_and_that_the_target_may_have_changed(self):
        self.install_demo_app()
        failed_apply = outcome(status="failed", operation="apply", version="1.0.1", snapshot=True, started=True)
        page = self.result_page(failed_apply, status="failed")
        self.assert_contains(
            page,
            "Update auf 1.0.1 fehlgeschlagen. Studio führt weiter demo-app 1.0.0 als installiert.",
            "Das Anwenden hatte begonnen; der VPS kann teilweise geändert sein.",
            "Rückweg: der Sicherheitspunkt von vor dem Update",
            Absent("Update nicht ausgeführt"),
        )

    def test_an_update_stopped_by_its_safety_point_says_that_it_did_not_run(self):
        self.install_demo_app()
        error = "Pflicht-Sicherheitspunkt fehlgeschlagen, das Update lief nicht: demo-app ließ sich nicht stoppen"
        page = self.result_page(
            outcome(status="failed", operation="apply", version="1.0.1", error=error), status="failed"
        )
        self.assertIn("Studio führt weiter demo-app 1.0.0 als installiert.", page)
        self.assertIn("das Update lief nicht", page)
        self.assertNotIn("teilweise geändert", page)

    def test_a_failed_first_install_and_a_failed_change_name_what_holds(self):
        page = self.result_page(outcome(status="failed", operation="apply", version="1.0.0", started=True), "failed")
        self.assertIn("demo-app gilt nicht als installiert. Das Anwenden hatte begonnen", page)
        self.install_demo_app()
        page = self.result_page(outcome(status="failed", operation="apply", version="1.0.0", started=True), "failed")
        self.assertIn("Änderung nicht angewendet. Studio führt demo-app 1.0.0 mit den bisherigen Werten.", page)

    def test_result_page_renders_failure_with_retry(self):
        page = self.result_page(
            outcome(status="failed", operation="validate", exit_code=1, retry_action="/target/demo-app/validate"),
            status="failed",
        )
        self.assertIn("Fehlgeschlagen", page)
        self.assertNotIn("Teilweise", page)
        self.assertIn("Erneut ausführen", page)

    def test_service_log_secrets_report_and_b3_artifact_appear_on_the_result_page(self):
        from vpsmith.platform.history import write_log

        project = Path(self.app.config["VPSMITH_DATA_DIR"]) / "open" / "ops"
        write_log(project, "c" * 32, "".join(f"journal line {index}\n" for index in range(300)))
        logs = self.result_page(outcome(operation="logs", operation_id="c" * 32))
        self.assertIn("journal line 299", logs)
        self.assertNotIn("journal line 99\n", logs)
        backup = self.result_page(outcome(operation="backup", artifact="demo-app-1.tar.zst.age"))
        self.assertIn('href="/module-backups/demo-app/demo-app-1.tar.zst.age"', backup)
        secrets = self.result_page(
            outcome(operation="export-secrets", version="1.0.0", recovered=("db",), unavailable=("admin",))
        )
        self.assert_contains(secrets, "Zurückgeholt: db", "Neu zu setzen:", "admin", Absent('name="replace"'))
        kept = self.result_page(outcome(operation="export-secrets", version="1.0.0", recovered=("db",), kept=("key",)))
        self.assert_contains(
            kept,
            "Abweichend, nicht übernommen:</strong> key",
            'action="/secrets/export/demo-app"',
            'name="version" value="1.0.0"',
            'name="replace" value="yes"',
            'name="confirmed" value="yes"',
            Absent("Alle deklarierten Secrets sind zurückgeholt."),
        )

    def test_unknown_operation_result_is_404(self):
        self.assertEqual(self.client.get(f"/operations/{'0' * 32}/result").status_code, 404)

    def test_malformed_operation_id_is_404(self):
        self.assertEqual(self.client.get("/operations/nope/result").status_code, 404)

    def test_a_missing_station_tool_is_named_on_the_result_and_logged(self):
        from unittest import mock

        from vpsmith.platform.model import State, TargetState
        from vpsmith.platform.state import save_state

        project = self.app.config["VPSMITH_CONTAINERS"].current.path
        save_state(project, State(project_name="ops", target=TargetState(host="203.0.113.5")))
        missing = FileNotFoundError(2, "No such file or directory", "ansible-playbook")
        with (
            mock.patch("vpsmith.platform.workflows.test_connection", side_effect=missing),
            self.assertLogs(self.app.logger, "ERROR") as logs,
        ):
            response = self.post("/target/test", _csrf=self.csrf("/target"))
            operation = self.registry.get(response.headers["Location"].rsplit("/", 1)[1])
            with operation.condition:
                operation.condition.wait_for(lambda: operation.status != "running", timeout=5)
        self.assertEqual(
            operation.result.error, "Zieloperation fehlgeschlagen: No such file or directory: ansible-playbook"
        )
        self.assertIn("FileNotFoundError", "".join(logs.output))
        self.assertIn("ansible-playbook", self.client.get(f"/operations/{operation.id}/result").get_data(as_text=True))

    def test_a_run_that_failed_to_connect_leads_to_the_step_that_helps(self):
        from unittest import mock

        from vpsmith.platform.model import State, TargetState
        from vpsmith.platform.state import save_state
        from vpsmith.platform.workflows import Outcome

        project = self.app.config["VPSMITH_CONTAINERS"].current.path
        save_state(project, State(project_name="ops", target=TargetState(host="203.0.113.5")))
        cases = (
            ('fatal: [managed]: UNREACHABLE! => {"msg": "Host key verification failed."}', "Host-Key geändert"),
            ('fatal: [managed]: UNREACHABLE! => {"msg": "port 22: Connection refused"}', "Ziel nicht erreichbar"),
            ('fatal: [managed]: FAILED! => {"msg": "curl: (7) Connection refused"}', None),  # the package's own task
        )
        steps = {"Host-Key geändert": ("Host-Key-Reset planen", "/target/host-key-reset/plan")}
        for line, hint in cases:
            with self.subTest(hint=hint):

                def failing(_ws, emit, line=line):
                    emit(line + "\n")
                    return Outcome("failed", exit_code=4, retry_action="/target/test")

                with mock.patch("vpsmith.platform.workflows.test_connection", side_effect=failing):
                    response = self.post("/target/test", _csrf=self.csrf("/target"))
                    operation = self.registry.get(response.headers["Location"].rsplit("/", 1)[1])
                    with operation.condition:
                        operation.condition.wait_for(lambda operation=operation: operation.status != "running", 5)
                page = self.client.get(f"/operations/{operation.id}/result").get_data(as_text=True)
                if hint is None:
                    self.assertNotIn("Diagnose:", page)
                    self.assertIn("Erneut ausführen", page)
                    continue
                label, action = steps.get(hint, ("Verbindungstest", "/target/test"))
                self.assertIn(f"<strong>Diagnose:</strong> {hint}", page)
                self.assertIn(f'action="{action}"', page)
                self.assertIn(label, page)
                self.assertNotIn("Erneut ausführen", page)

    def test_operation_starts_without_sse_and_live_url_resumes_it(self):
        started, release = threading.Event(), threading.Event()

        def task(emit, operation_id):
            started.set()
            release.wait(2)
            return SimpleNamespace(status="success", operation_id=operation_id, exit_code=0)

        operation = self.registry.start(
            "Prüfen", task, session_id=self.app.config["VPSMITH_CONTAINERS"].current.session_id
        )
        try:
            self.assertTrue(started.wait(1))
            self.assertEqual(operation.status, "running")
            self.assertEqual(self.client.get(f"/operations/{operation.id}").status_code, 200)
        finally:
            release.set()
        with operation.condition:
            operation.condition.wait_for(lambda: operation.status != "running", timeout=2)
        self.assertEqual(self.client.get(f"/operations/{operation.id}").status_code, 302)


class HistoryFilterTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.new_project("hist")
        self.project = Path(self.app.config["VPSMITH_DATA_DIR"]) / "open" / "hist"
        write_history(self.project, [entry("app-a"), entry("app-b", status="failed", duration=8.5)])

    def test_history_lists_duration_and_error(self):
        self.assert_page("/history", "3.2 s", "8.5 s", "app-a", "app-b")

    def test_history_filters_by_package(self):
        page = self.client.get("/history?package=app-b").get_data(as_text=True)
        self.assertIn(">app-b 1.0.0</td>", page)
        self.assertNotIn(">app-a 1.0.0</td>", page)

    def test_a_run_shows_as_one_action_with_its_steps(self):
        def step(operation, package_id, started, status="success"):
            return {**entry(package_id, operation, status), "started_at": f"2026-10-28T10:00:0{started}+00:00"}

        run = {**entry("project", "snapshot-all", "partial"), "started_at": "2026-10-28T10:00:00+00:00"}
        write_history(
            self.project,
            [step("stop", "app-a", 1), step("start", "app-a", 2), step("validate", "app-c", 3, "failed"), run],
        )
        page = self.client.get("/history").get_data(as_text=True)
        self.assert_contains(page, "Alle sichern", "<summary>3 Schritte</summary>", ">Teilweise")
        self.assertNotIn('<option value="project"', page)  # no package of its own
        filtered = self.client.get("/history?package=app-c").get_data(as_text=True)
        self.assertIn("Alle sichern", filtered)  # one of its steps checked app-c
        self.assertIn("Noch keine Operationen.", self.client.get("/history?package=app-x").get_data(as_text=True))

    def test_activities_show_a_hundred_actions_per_page_newest_first(self):
        actions = [
            {**entry("app-a" if index % 2 else "app-b"), "operation_id": f"{index:032x}"} for index in range(150)
        ]
        write_history(self.project, actions)
        self.assert_entries(
            "/history",
            100,
            f'href="/logs/{149:032x}"',  # the newest
            Absent(f'href="/logs/{49:032x}"'),
            'href="/history?seite=2">Ältere Aktivitäten</a>',
        )
        self.assert_entries(
            "/history?seite=2", 50, 'href="/history?seite=1">Neuere Aktivitäten</a>', Absent("Ältere Aktivitäten")
        )
        self.assert_entries("/history?package=app-a", 75, Absent("Ältere Aktivitäten"))  # 75 entries fit on one page

    def assert_entries(self, path, count, *parts):
        """The page at the path shows `count` entries of the history. Then it has each part, but no `Absent` part."""
        page = self.client.get(path).get_data(as_text=True)
        self.assertEqual(page.count(">Protokoll anzeigen</a>"), count)
        self.assert_contains(page, *parts)

    def test_large_log_view_is_bounded_but_download_is_complete(self):
        from vpsmith.platform.history import write_log
        from vpsmith.platform.tools import OUTPUT_LIMIT

        identifier = "b" * 32
        text = "first line\n" + "x" * (OUTPUT_LIMIT * 2) + "\nlast line\n"
        write_log(self.project, identifier, text)
        page = self.client.get(f"/logs/{identifier}").get_data(as_text=True)
        self.assertLess(len(page), OUTPUT_LIMIT + 20000)
        self.assert_contains(page, Absent("first line"), "last line", "Earlier output omitted")
        with self.client.get(f"/logs/{identifier}?download=1") as response:
            self.assertEqual(response.get_data(as_text=True), text)
            self.assertIn("attachment", response.headers["Content-Disposition"])


if __name__ == "__main__":
    import unittest

    unittest.main()
