"""The language of the UI: the choice of the user, else the browser language. It never goes into the project."""

from support import PASSWORD, Absent, StudioTestBase

from vpsmith.platform.history import read_history


class LanguageTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()

    def heading(self, accepted):
        self.client.environ_base["HTTP_ACCEPT_LANGUAGE"] = accepted
        page = self.client.get("/").get_data(as_text=True)
        return page.split('<html lang="')[1][:2], "<h1>Projekte</h1>" in page, "<h1>Projects</h1>" in page

    def choose(self, language, page="/"):
        return self.post("/language", language=language, next=page, _csrf=self.csrf(page))

    def test_the_browser_language_selects_the_start_language(self):
        for accepted in ("de", "de-AT,de;q=0.9,en;q=0.8", "fr;q=0.9,de;q=0.8"):
            with self.subTest(accepted=accepted):
                self.assertEqual(self.heading(accepted), ("de", True, False))
        for accepted in ("en-US,en;q=0.9", "en,de;q=0.5", "fr-FR", ""):
            with self.subTest(accepted=accepted):
                self.assertEqual(self.heading(accepted), ("en", False, True))

    def test_the_choice_wins_over_the_browser_and_stays(self):
        response = self.choose("en")
        self.assertEqual((response.status_code, response.headers["Location"]), (302, "/"))
        self.assertIn("Max-Age=31536000", response.headers["Set-Cookie"])
        self.assertEqual(self.heading("de"), ("en", False, True))
        self.choose("de")
        self.assertEqual(self.heading("en"), ("de", True, False))

    def test_only_known_languages_and_pages_are_accepted(self):
        self.assertEqual(self.choose("fr").status_code, 400)
        for page in ("https://evil.example", "//evil.example", "/target", ""):
            response = self.post("/language", language="en", next=page, _csrf=self.csrf())
            self.assertEqual(response.headers["Location"], "/", page)

    def test_the_project_page_has_the_choice_and_the_project_never_keeps_it(self):
        self.new_project("lang")
        project = self.app.config["VPSMITH_CONTAINERS"].current.path
        files = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
        self.assertEqual(self.choose("en", "/settings").headers["Location"], "/settings")
        self.assert_page("/settings", "Close project", 'lang="en" aria-pressed="true"', Absent("Projekt schließen"))
        self.assertEqual({path: path.read_bytes() for path in project.rglob("*") if path.is_file()}, files)

    def test_the_language_changes_while_an_operation_runs(self):
        import threading

        self.new_project("busy")
        release = threading.Event()
        registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]
        session_id = self.app.config["VPSMITH_CONTAINERS"].current.session_id
        operation = registry.start("run", lambda _emit, _id: release.wait(5), session_id=session_id)
        try:
            self.assertEqual(self.choose("en", "/settings").status_code, 302)
        finally:
            release.set()
            list(registry.events(operation.id))

    def test_the_pages_for_an_error_follow_the_language(self):
        self.new_project("errors")
        for language, cloud_init, page in (
            ("en", "This project has no cloud-init yet.", "This page does not exist."),
            ("de", "Dieses Projekt hat noch keine Cloud-init.", "Diese Seite gibt es nicht."),
        ):
            self.choose(language)
            self.assert_response(self.client.get("/setup/downloads?type=cloud-init"), 404, cloud_init)
            self.assert_response(self.client.get("/unknown"), 404, page)
            self.assert_response(self.client.get("/target/test"), 405, page)  # the address of a form, opened again
        stranger = self.app.test_client().get("/", headers={"Accept-Language": "de"})
        self.assert_response(stranger, 403, "Öffne VPSmith Studio über den Zugangslink")

    def test_errors_follow_the_language_while_logs_stay_english(self):
        self.new_project("logs")
        for language, error, button in (
            ("en", "The current project password is wrong.", "Change project password"),
            ("de", "Das aktuelle Projekt-Passwort ist falsch.", "Projekt-Passwort ändern"),
        ):
            self.choose(language, "/settings")
            wrong = self.post(
                "/project/password",
                current_password="wrong password!!",
                new_password="another password",
                new_password_confirm="another password",
                old_copies="yes",
                _csrf=self.csrf("/settings"),
            )
            self.assert_response(wrong, 400, error, button)
        self.post(
            "/project/password",
            current_password=PASSWORD,
            new_password="another password",
            new_password_confirm="another password",
            old_copies="yes",
            _csrf=self.csrf("/settings"),
        )
        project = self.app.config["VPSMITH_CONTAINERS"].current.path
        log = (project / read_history(project)[-1]["log_path"]).read_text(encoding="utf-8")
        self.assertIn("Changed the project password.", log)


if __name__ == "__main__":
    import unittest

    unittest.main()
