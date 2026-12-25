import os
import shutil
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from package_support import MODULE, WITH_DATA, WITH_INPUT, PackageTestBase, git, release_ref, remote_git_fails
from support import Absent, StudioTestBase, authorized_client, fake_age_tools, plan_token

from vpsmith.platform import gitsync
from vpsmith.platform.gitsync import GitStatus, GitSyncError
from vpsmith.platform.history import read_history
from vpsmith.studio import create_app


class WorkbenchTests(PackageTestBase):
    def test_list_page_shows_pipeline_card(self):
        page = self.client.get("/packages").text
        self.assert_contains(page, "demo-app", 'href="/packages/demo-app/edit">Bearbeiten</a>', "Freigabe planen")
        self.assert_contains(page, Absent("Werkstatt"), Absent("PAT prüfen"))

    def test_list_page_flags_changed_files(self):
        self.tag_head("1.0.0")
        self.write_package(manifest=MODULE.format(version="1.0.0") + "# local edit\n")
        self.assertIn("1 Datei(en) noch nicht freigegeben", self.client.get("/packages").text)

    def test_detail_and_edit_pages_split_workbench(self):
        detail = self.client.get("/packages/demo-app").text
        self.assert_contains(detail, "Arbeitsstand", "Letzte Freigabe", "Installiert", "Version freigeben")
        self.assert_contains(detail, 'href="/packages/demo-app/edit">Bearbeiten</a>', 'id="naechster-schritt"')
        self.assert_contains(detail, "Noch keine Freigaben", Absent('id="editor-form"'), Absent("Package-Vertrag"))
        edit = self.client.get("/packages/demo-app/edit").text
        self.assert_contains(
            edit,
            'data-path="module.yaml"',
            "<summary>ansible</summary>",
            'data-path="ansible/apply.yml" data-deletable="0">apply.yml</a>',
            Absent("Package-Vertrag"),
            Absent("Pflichtdatei"),
            'id="editor-form"',
            "/static/package-workbench.js",
            'id="workbench-splitter"',
            'id="history-toggle"',
            ">Speichern</button>",
            Absent("Speichern = Commit"),
            'title="Speichern (Strg+S)"',
            'action="/project/release/demo-app/plan"',
            'href="/packages/demo-app">Schließen</a>',
            "Datei anlegen",
        )

    def test_workbench_release_history_and_diff_page(self):
        self.tag_release("1.0.0", "r1")
        self.tag_release("1.0.1", "r2")
        self.assert_page("/packages/demo-app", "1.0.0", "1.0.1", "Diff 1.0.0 → 1.0.1", "vpsmith/demo-app/1.0.1")
        self.assertIn("demo-app", self.client.get("/packages/demo-app/release-diff?old=&new=1.0.0").text)
        self.assert_response(self.client.get("/packages/demo-app/release-diff?old=1.0.0&new=1.0.1"), 200, "1.0.0")
        missing = self.client.get("/packages/demo-app/release-diff?old=9.9.9&new=1.0.1")
        self.assertEqual(missing.status_code, 404)

    def test_package_page_points_to_target_setup_when_no_target_exists(self):
        self.tag_release("1.0.0", "r1")
        page = self.client.get("/packages/demo-app").text
        self.assert_contains(page, "Ziel-VPS verbinden", 'href="/setup"', Absent("Freigabe erforderlich"))
        self.assert_contains(page, "<span>Ziel</span>", "offen")

    def test_create_and_delete_optional_file(self):
        response = self.post_form("/packages/demo-app/files/create", path="ansible/extra.yml")
        self.assertEqual(response.status_code, 302, response.text)
        self.assert_location(response, "/packages/demo-app/edit?file=ansible/extra.yml&done=file-created")
        self.assertTrue((self.repo / "packages/demo-app/ansible/extra.yml").is_file())
        page = self.client.get("/packages/demo-app/edit?file=ansible/extra.yml").text
        self.assertIn('data-path="ansible/extra.yml" data-deletable="1">extra.yml</a>', page)
        self.assertRegex(page, r'<form id="delete-file-form"[^>]*method="post"[^>]*>')
        response = self.post_form("/packages/demo-app/files/delete", path="ansible/extra.yml")
        self.assert_redirect(response, "/packages/demo-app/edit?done=file-deleted")
        self.assertFalse((self.repo / "packages/demo-app/ansible/extra.yml").exists())
        self.assertIn("Datei gelöscht", self.client.get(response.headers["Location"]).text)

    def test_required_file_delete_is_rejected(self):
        response = self.post_form("/packages/demo-app/files/delete", path="ansible/validate.yml")
        self.assertEqual(response.status_code, 409)
        self.assertTrue((self.repo / "packages/demo-app/ansible/validate.yml").is_file())

    def test_required_file_aliases_and_internal_symlinks_are_rejected(self):
        required = self.repo / "packages/demo-app/ansible/validate.yml"
        for alias in ("ansible//validate.yml", "ansible/./validate.yml"):
            with self.subTest(alias=alias):
                self.assertEqual(self.post_form("/packages/demo-app/files/delete", path=alias).status_code, 400)
                self.assertTrue(required.is_file())
        (required.parent / "alias.yml").symlink_to(required.name)
        self.assertEqual(self.post_form("/packages/demo-app/files/delete", path="ansible/alias.yml").status_code, 400)
        self.assertTrue(required.is_file())
        self.assert_page("/packages/demo-app/edit", 'title="Nicht im Browser bearbeitbar">alias.yml</span>')

    def test_broken_package_is_visible_and_repairable(self):
        (self.repo / "packages/demo-app/module.yaml").write_text("schema: 99\n", encoding="utf-8")
        self.assert_page("/packages", "Ungültige Packages", "module.yaml reparieren")
        detail = self.client.get("/packages/demo-app").text
        self.assert_contains(detail, "Package-Definition ungültig", 'href="/packages/demo-app/edit">Bearbeiten</a>')
        self.assertNotIn('id="editor-form"', detail)
        edit = self.client.get("/packages/demo-app/edit").text
        self.assert_contains(edit, "Package-Definition ungültig", 'data-file="module.yaml"', "schema: 99")
        self.assertNotIn("Package-Vertrag", edit)
        self.assertEqual(self.post_form("/packages/demo-app/files/delete", path="ansible/apply.yml").status_code, 409)

    def test_an_invalid_working_manifest_keeps_the_installed_release_operable(self):
        self.tag_release("1.0.0", "release", manifest=WITH_INPUT.format(version="1.0.0"))
        self.install("1.0.0", applied=("1.0.0",), values={"greeting": "saved value"})
        saved = self.post_form("/editor/demo-app/module.yaml", content="schema: 99\n", format="json")
        self.assertEqual(saved.status_code, 200)
        page = self.client.get("/packages/demo-app").text
        self.assert_contains(page, "Package-Definition ungültig", 'action="/target/demo-app/validate"')
        self.assert_contains(page, 'action="/target/demo-app/plan/remove"', 'action="/internal-snapshots/demo-app"')
        self.assert_contains(
            page, "Konfiguration ändern", 'value="saved value"', Absent('action="/project/release/demo-app/plan"')
        )
        plan = self.post_form("/target/demo-app/plan/apply", version="1.0.0", input_greeting="new value")
        self.assertEqual(plan.status_code, 200, plan.text)

    def test_a_missing_working_package_does_not_hide_the_installed_release(self):
        self.tag_release("1.0.0", "release")
        self.install("1.0.0", applied=("1.0.0",))
        shutil.rmtree(self.repo / "packages/demo-app")
        self.assert_page("/packages/demo-app", "Package-Definition ungültig", 'action="/target/demo-app/validate"')

    def test_manifest_id_mismatch_stays_in_repair_only_mode(self):
        self.write_package(manifest=MODULE.format(version="1.0.0").replace("id: demo-app", "id: other-app"))

        page = self.client.get("/packages/demo-app").text

        self.assert_contains(page, "Package-Definition ungültig", "package id must match its directory name")

    def test_release_plan_and_confirmation_reject_manifest_id_change(self):
        token = self.plan_release()
        self.write_package(manifest=MODULE.format(version="1.0.0").replace("id: demo-app", "id: other-app"))

        self.assertEqual(self.post_form("/project/release/demo-app/plan").status_code, 400)
        confirmation = self.post_form("/project/release/confirm", plan_token=token, confirmed="yes")
        self.assertEqual(confirmation.status_code, 409)
        self.assertEqual(git("tag", "--list", "vpsmith/other-app/*", cwd=self.repo).stdout, "")

    def test_local_release_creates_authoritative_local_tag_without_origin(self):
        plan = self.post_form("/project/release/demo-app/plan")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan_token(plan.text)

        confirmation = self.post_form("/project/release/confirm", plan_token=token, confirmed="yes")

        self.assertEqual(confirmation.status_code, 302, confirmation.text)
        tags = git("tag", "--list", cwd=self.repo).stdout.splitlines()
        self.assertIn("vpsmith/demo-app/1.0.0", tags)
        self.assertEqual(git("remote", cwd=self.repo).stdout.strip(), "")
        self.assertTrue((self.project / "releases/demo-app/1.0.0/.vpsmith-release.json").is_file())
        action = read_history(self.project)[-1]  # "Aktivitäten" names the release
        self.assertEqual(
            (action["operation"], action["package_id"], action["package_version"]), ("release", "demo-app", "1.0.0")
        )
        self.assertIn("Freigabe vpsmith/demo-app/1.0.0 auf Commit", (self.project / action["log_path"]).read_text())

    def test_release_plan_warns_when_persistent_data_has_no_stop_and_start(self):
        with_data = MODULE.format(version="1.0.0").replace("persistent_paths: []", "persistent_paths: [/srv/demo-app]")
        self.write_package(manifest=with_data)
        git("commit", "-am", "data", cwd=self.repo)
        self.assertIn("Persistente Daten ohne", self.post_form("/project/release/demo-app/plan").text)
        self.write_playbooks("stop", "start")
        self.commit("stop and start")
        page = self.post_form("/project/release/demo-app/plan").text
        self.assert_contains(page, "freigeben", Absent("Persistente Daten ohne"))

    def change_after_the_plan(self, change):
        """Change the package after the release plan: a tracked file, a staged file or a new file."""
        if change == "untracked":
            (self.repo / "packages/demo-app/unreviewed.txt").write_text("unreviewed\n")
            return
        path = self.repo / "packages/demo-app/ansible/apply.yml"
        path.write_text(path.read_text() + "# unreviewed\n")
        if change == "staged":
            git("add", "--", str(path), cwd=self.repo)

    def test_release_confirmation_rejects_later_dirty_content(self):
        for change in ("tracked", "staged", "untracked"):
            with self.subTest(change=change):
                token = self.plan_release()
                self.change_after_the_plan(change)
                response = self.post_form("/project/release/confirm", plan_token=token, confirmed="yes")
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(git("tag", "--list", cwd=self.repo).stdout.strip(), "")
                git("reset", "--hard", "HEAD", cwd=self.repo)
                (self.repo / "packages/demo-app/unreviewed.txt").unlink(missing_ok=True)

    def test_scaffold_creation_and_duplicate_guard(self):
        response = self.post_form("/packages/create", package_id="my-app", kind="app")
        self.assertEqual(response.status_code, 302, response.text)
        self.assertTrue((self.repo / "packages/my-app/module.yaml").is_file())
        self.assertTrue((self.repo / "packages/my-app/ansible/remove.yml").is_file())
        page = self.client.get("/packages/my-app/edit").text
        self.assertIn("0.1.0", page)
        duplicate = self.post_form("/packages/create", package_id="my-app", kind="core")
        self.assert_response(
            duplicate, 400, "Ein Package my-app existiert bereits.", 'value="my-app" placeholder="mein-package"'
        )
        self.assertRegex(duplicate.text, r'<option value="core" selected>')

    def test_adopt_preview_then_adopt_jumps_to_edit_page(self):
        self.assert_response(self.client.get("/packages/adopt/n8n-podman"), 200, "Beispiel übernehmen")
        response = self.post_form("/project/examples/adopt", package_id="n8n-podman")
        self.assert_redirect(response, "/packages/n8n-podman/edit?done=adopted")
        self.assertIn("Beispiel übernommen", self.client.get(response.headers["Location"]).text)
        self.assertTrue((self.repo / "packages/n8n-podman/module.yaml").is_file())

    def test_editor_loads_json_and_save_returns_commit(self):
        content = self.client.get("/editor/demo-app/module.yaml?format=json")
        self.assertEqual(content.status_code, 200)
        self.assertIn("demo-app", content.get_json()["content"])
        plain = self.client.get("/editor/demo-app/module.yaml")
        self.assert_redirect(plain, "/packages/demo-app/edit?file=module.yaml")
        response = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"), format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("commit", response.get_json())
        self.assertFalse(response.get_json()["pushed"])
        edit = self.client.get("/packages/demo-app/edit?file=module.yaml").text
        self.assertIn('class="file-link active" data-path="module.yaml"', edit)

    def test_file_history_diff_and_restore_content_create_a_new_commit(self):
        initial = git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()
        manifest = self.repo / "packages/demo-app/module.yaml"
        first = self.commit_file(manifest, MODULE.format(version="1.0.1"), "first manifest edit")
        latest = self.commit_file(manifest, MODULE.format(version="1.0.2"), "second manifest edit")
        playbook = self.repo / "packages/demo-app/ansible/apply.yml"
        before_restore = self.commit_file(playbook, "---\n- name: unrelated\n", "unrelated playbook edit")

        history = self.client.get("/editor/demo-app/module.yaml?format=json&history=1")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.headers["Cache-Control"], "no-store")
        entries = history.get_json()["history"]
        self.assertEqual([entry["commit"] for entry in entries], [latest, first, initial])
        self.assertEqual(entries[0]["subject"], "second manifest edit")
        self.assertRegex(entries[0]["committed_at"], r"^\d{4}-\d\d-\d\dT")

        comparison = self.client.get(f"/editor/demo-app/module.yaml?format=json&revision={initial}")
        self.assertEqual(comparison.status_code, 200)
        payload = comparison.get_json()
        self.assertIn("version: 1.0.0", payload["content"])
        self.assert_contains(payload["diff"], "-version: 1.0.0", "+version: 1.0.2")
        current = git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()
        self.assertEqual(current, before_restore)
        self.assertEqual(git("status", "--porcelain", cwd=self.repo).stdout, "")
        unknown = self.client.get("/editor/demo-app/module.yaml?format=json&revision=" + "c" * 40)
        self.assertEqual(unknown.status_code, 404)

        restored = self.post_form("/editor/demo-app/module.yaml", content=payload["content"], format="json")
        self.assertEqual(restored.status_code, 200)
        after_restore = git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()
        self.assertNotEqual(after_restore, before_restore)
        self.assertEqual(git("merge-base", "--is-ancestor", before_restore, after_restore, cwd=self.repo).returncode, 0)
        self.assertEqual(manifest.read_text(encoding="utf-8"), payload["content"])

    def test_file_revision_diff_leaves_out_other_package_files(self):
        initial = self.head()
        self.write_package(version="1.0.1")
        (self.repo / "packages/demo-app/ansible/apply.yml").write_text("---\n- name: unrelated\n", encoding="utf-8")
        git("commit", "-qam", "manifest and playbook edit", cwd=self.repo)

        diff = self.client.get(f"/editor/demo-app/module.yaml?format=json&revision={initial}").get_json()["diff"]

        self.assert_contains(diff, "+version: 1.0.1", Absent("apply.yml"))

    def test_browser_line_endings_never_rewrite_a_whole_file(self):
        manifest = self.repo / "packages/demo-app/module.yaml"
        before = git("rev-parse", "HEAD", cwd=self.repo).stdout
        crlf = manifest.read_text().replace("\n", "\r\n")
        unchanged = self.post_form("/editor/demo-app/module.yaml", content=crlf, format="json")
        self.assertEqual(unchanged.get_json(), {"unchanged": True})
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo).stdout, before)
        edited = manifest.read_text().replace("\n", "\r\n") + "# one line\r\n"
        self.post_form("/editor/demo-app/module.yaml", content=edited, format="json")
        self.assertNotIn(b"\r", manifest.read_bytes())
        stat = git("diff", "--numstat", "HEAD~1", "HEAD", cwd=self.repo).stdout.split()
        self.assertEqual(stat[:2], ["1", "0"])

    def test_missing_required_secret_stays_on_the_package_page(self):
        manifest = MODULE.format(version="1.0.0").replace("secrets: []", "secrets:\n  - id: token\n    source: user")
        self.write_package(manifest=manifest)
        git("commit", "-am", "secret", cwd=self.repo)
        self.tag_head("1.0.0")
        self.save_target(host="203.0.113.10", bootstrap_complete=True, core=release_ref("core-x"))
        response = self.post_form("/target/demo-app/plan/apply", version="1.0.0")
        self.assert_response(response, 400, "Pflicht-Secret fehlt: token.")
        self.assertIn('name="secret_token" autocomplete="new-password" required aria-invalid="true"', response.text)

    def test_a_card_leads_to_the_step_of_its_package_page(self):
        self.tag_head("1.0.0")
        other = release_ref("core-z")  # the core of demo-app is core-x
        self.save_target(host="203.0.113.10", bootstrap_complete=True, core=other)
        card = self.client.get("/packages").text
        self.assertIn('href="/packages/demo-app#naechster-schritt">Core erforderlich</a>', card)
        self.assertNotIn("installieren", card)  # the card used to offer what the page refuses
        self.assertIn("<h2>Core erforderlich</h2>", self.client.get("/packages/demo-app").text)

    def test_editor_save_redirects_to_edit_page(self):
        response = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.0"))
        self.assert_redirect(response, "/packages/demo-app/edit?file=module.yaml")
        changed = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"))
        self.assertIn("done=saved&commit=", changed.headers["Location"])
        self.assertIn("Commit ", self.client.get(changed.headers["Location"]).text)

    def test_editor_no_js_save_error_returns_visible_git_marker(self):
        with mock.patch("vpsmith.studio.package_editor.commit_changes", side_effect=GitSyncError("failed")):
            response = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("git=failed", response.headers["Location"])
        self.assertIn("Git-Speicherung fehlgeschlagen", self.client.get(response.headers["Location"]).text)

    def test_saved_edit_after_release_offers_next_release(self):
        self.tag_release("1.0.0", "r1")
        saved = self.post_form("/editor/demo-app/ansible/apply.yml", content="---\n- name: changed\n", format="json")
        self.assertEqual(saved.status_code, 200)
        self.assertIn("Freigabe planen", self.client.get("/packages/demo-app").text)
        plan = self.post_form("/project/release/demo-app/plan")
        self.assertEqual(plan.status_code, 200)
        page = plan.text
        self.assert_contains(page, "<code>version: 1.0.0</code> → <code>version: 1.0.1</code>", "1.0.0 → 1.0.1")
        self.assert_contains(page, "data-diff-review", "Alle aufklappen")
        self.assertEqual(page.count('form="release-form"'), 2)

    def test_symlinked_package_root_cannot_escape_workbench(self):
        (self.repo / "packages/escape").symlink_to(self.project, target_is_directory=True)
        self.assertEqual(self.client.get("/editor/escape/age/identity.txt?format=json").status_code, 404)
        self.assertIn("package directory must not be a symbolic link", self.client.get("/packages").text)

    def test_package_navigation_never_waits_for_remote_refresh(self):
        self.enable_github_remote()
        with mock.patch("vpsmith.studio.routes_packages.fetch_status", side_effect=GitSyncError("offline")) as refresh:
            listing = self.client.get("/packages")
            detail = self.client.get("/packages/demo-app")
            edit = self.client.get("/packages/demo-app/edit")
        refresh.assert_not_called()
        for response in (listing, detail, edit):
            self.assertEqual(response.status_code, 200, response.request.path)
        for response, part in ((listing, "demo-app"), (detail, "Arbeitsstand"), (edit, 'id="editor-form"')):
            self.assertIn(part, response.text)

    def test_github_editor_save_and_history_use_the_local_repository(self):
        self.enable_github_remote()
        saved = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"), format="json")
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.get_json()["pushed"])
        self.assertIn("version: 1.0.1", git("show", "main:packages/demo-app/module.yaml", cwd=self.bare).stdout)
        page = self.client.get("/packages/demo-app/edit").text
        self.assert_contains(
            page, 'data-source-kind="github"', ">Speichern</button>", Absent("Speichern = Commit &amp; Push")
        )
        with remote_git_fails(AssertionError, "remote Git in file history"):
            history = self.client.get("/editor/demo-app/module.yaml?format=json&history=1")
            revision = history.get_json()["history"][-1]["commit"]
            comparison = self.client.get(f"/editor/demo-app/module.yaml?format=json&revision={revision}")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(comparison.status_code, 200)

    def test_a_save_while_github_is_ahead_stays_local_until_it_is_set_onto_github(self):
        self.enable_github_remote()
        self.push_from_elsewhere("packages/demo-app/ansible/remove.yml", "---\n- name: edited elsewhere\n")
        saved = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"))
        self.assertIn("git=behind", saved.headers["Location"])
        edit = self.client.get(saved.headers["Location"]).text
        self.assert_contains(edit, "<strong>Lokal gespeichert.</strong>", "Auf GitHub-Stand nachziehen")
        self.assertIn("version: 1.0.1", git("show", "main:packages/demo-app/module.yaml", cwd=self.repo).stdout)
        self.assertIn("version: 1.0.0", git("show", "main:packages/demo-app/module.yaml", cwd=self.bare).stdout)
        listing = self.client.get("/packages").text
        self.assert_contains(listing, "Lokale Commits und GitHub weichen ab.", 'href="/project/sync/unpublished.patch"')

        rebased = self.post_form("/project/sync/rebase", next="/packages/demo-app/edit", file="module.yaml")
        self.assert_location(rebased, "/packages/demo-app/edit?file=module.yaml&done=rebased")
        self.assertEqual(self.head(), self.head(self.bare))
        self.assertEqual(read_history(self.project)[-1]["operation"], "git-rebase")
        on_github = git("show", "main:packages/demo-app/module.yaml", cwd=self.bare).stdout
        self.assertIn("version: 1.0.1", on_github)
        self.assertIn("edited elsewhere", (self.repo / "packages/demo-app/ansible/remove.yml").read_text())
        self.assert_page("/packages?done=rebased", "Deine Commits liegen jetzt hinter dem GitHub-Stand")

    def test_a_real_conflict_changes_nothing_and_github_state_is_taken_only_when_confirmed(self):
        self.enable_github_remote()
        self.push_from_elsewhere("packages/demo-app/module.yaml", MODULE.format(version="1.0.2"))
        saved = self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"), format="json")
        self.assertEqual(saved.status_code, 400)
        self.assertEqual((saved.get_json()["behind"], saved.get_json()["saved"]), (True, True))
        local = self.head()

        conflict = self.post_form("/project/sync/rebase")
        self.assert_response(conflict, 400, "Konflikt in packages/demo-app/module.yaml; Studio hat nichts geändert.")
        self.assert_untouched(local)

        patch = self.client.get("/project/sync/unpublished.patch")
        self.assertEqual(patch.headers["Content-Disposition"], "attachment; filename=pkg-lokale-commits.patch")
        self.assertIn("+version: 1.0.1", patch.text)
        refused = self.post_form("/project/sync/adopt")
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.head(), local)
        adopted = self.post_form("/project/sync/adopt", confirm="yes")
        self.assert_location(adopted, "/packages?done=github-adopted")
        self.assertEqual(self.head(), self.head(self.bare))
        action = read_history(self.project)[-1]
        self.assertEqual(action["operation"], "git-adopt")
        self.assertIn(self.head(), (self.project / action["log_path"]).read_text())
        self.assertIn("version: 1.0.2", (self.repo / "packages/demo-app/module.yaml").read_text())

    def test_rebase_and_adopt_never_strand_a_release_tag_github_lacks(self):
        self.enable_github_remote()
        self.push_from_elsewhere("packages/demo-app/ansible/remove.yml", "---\n- name: edited elsewhere\n")
        self.post_form("/editor/demo-app/module.yaml", content=MODULE.format(version="1.0.1"))
        git("tag", "vpsmith/demo-app/1.0.1", cwd=self.repo)  # for example left by an interrupted release
        local = self.head()
        for action, form in (("/project/sync/rebase", {}), ("/project/sync/adopt", {"confirm": "yes"})):
            with self.subTest(action=action):
                response = self.post_form(action, **form)
                self.assert_response(response, 400, "Freigabe-Tag vpsmith/demo-app/1.0.1 hängt an einem Commit")
                self.assertEqual(self.head(), local)

    def test_workbench_css_is_wide_resizable_and_stacks_on_small_screens(self):
        self.assert_page(
            "/static/studio.css",
            "html{scrollbar-gutter:stable}main{margin:0;padding:1.5rem}",
            Absent("max-width:960px"),
            Absent("calc(100vw - 2rem)"),
            "grid-template-columns:minmax(220px,var(--tree-width)) 9px minmax(520px,1fr)",
            "@media (max-width:56rem)",
            ".workbench-splitter{display:none}",
            ".workbench-editor .CodeMirror{height:60vh;min-height:0}",
            # The page scrolls as usual. The tree and the editor scroll in a row with the height of the viewport.
            Absent("overflow:hidden}body:has(.package-edit)"),
            Absent("body:has(.package-edit){height:100vh"),
            ".package-edit .workbench{grid-template-rows:calc(100vh - 7rem)}",
            ".package-edit .workbench-editor .CodeMirror{height:auto;flex:1;min-height:20rem}",
            # Each entry of the navigation keeps the width of its bold text. Thus no entry moves when the area changes.
            ".shell-nav a::after{content:attr(data-label);font-weight:600;height:0;visibility:hidden",
        )
        script = self.client.get("/static/package-workbench.js")
        self.assert_response(script, 200, "vpsmith.workbench.treeWidth", "restore-revision")

    def test_dashboard_remote_refresh_reports_outage_as_json(self):
        self.enable_github_remote()
        self.assertEqual(self.client.get("/project/github/status").status_code, 405)
        self.assertEqual(self.client.post("/project/github/status", data={"_csrf": self.csrf()}).status_code, 403)
        with mock.patch("vpsmith.studio.routes_target.fetch_status", side_effect=GitSyncError("offline")):
            response = self.post_form("/project/github/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["kind"], "unreachable")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_the_status_refresh_returns_the_next_action_card_for_the_fresh_state(self):
        self.enable_github_remote()
        self.assertIn('id="next-action"', self.client.get("/target").text)
        with mock.patch("vpsmith.studio.routes_target.fetch_status", side_effect=GitSyncError("offline")):
            card = self.post_form("/project/github/status").get_json()["action_html"]
        self.assertIn('<section class="next-action" id="next-action">', card)  # the script swaps this section
        self.assertIn("GitHub nicht erreichbar", card)

    def test_main_navigation_never_contacts_github(self):
        self.enable_github_remote()
        self.tag_release("1.0.0", "release")
        with remote_git_fails(AssertionError, "remote Git on page GET"):
            for path in (
                "/target",
                "/packages",
                "/packages/demo-app",
                "/packages/demo-app/edit",
                "/packages/demo-app/release-diff?new=1.0.0",
                "/history",
                "/project-backups",
                "/setup",
                "/settings",
            ):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 200)

    def test_dashboard_refresh_uses_one_remote_fetch_for_branch_and_tags(self):
        self.enable_github_remote()
        with mock.patch.object(gitsync, "_git", wraps=gitsync._git) as git_call:
            response = self.post_form("/project/github/status")
        self.assertEqual(response.status_code, 200)
        remote = [call for call in git_call.call_args_list if call.args[1][0] in {"fetch", "ls-remote"}]
        self.assertEqual([call.args[1] for call in remote], [["fetch", "--prune", "--tags", "origin"]])
        self.assertEqual(remote[0].kwargs["timeout"], gitsync.STATUS_TIMEOUT)  # it only informs

    def test_installed_release_is_operated_while_github_is_unreachable(self):
        self.enable_github_remote()
        self.tag_release("1.0.0", "release")
        self.tag_release("1.0.1", "next release")
        self.install("1.0.0", applied=())
        started = []

        def start_stream(title, task, *, package, **_):
            started.append(package)
            return "started", 303

        with (
            remote_git_fails(GitSyncError, "GitHub is unreachable"),
            mock.patch("vpsmith.studio.routes_target.start_stream", side_effect=start_stream),
        ):
            for operation in ("validate", "stop", "logs"):
                with self.subTest(operation=operation):
                    self.assertEqual(self.post_form(f"/target/demo-app/{operation}").status_code, 303)
            # The installed version is verified against the release catalog, so it can be applied again.
            reapplied = self.post_form("/target/demo-app/plan/apply", version="1.0.0")
            # Installing another version still verifies it freshly against GitHub.
            planned = self.post_form("/target/demo-app/plan/apply", version="1.0.1")
        self.assertEqual(reapplied.status_code, 200, reapplied.text)
        self.assertIn("Änderung anwenden", reapplied.text)
        self.assert_response(planned, 404, "Freigabe nicht verfügbar")
        tagged = git("rev-parse", "vpsmith/demo-app/1.0.0^{commit}", cwd=self.repo).stdout.strip()
        self.assertEqual({package.release_commit for package in started}, {tagged})

    def test_a_package_without_data_offers_the_way_back_to_the_version_an_update_replaced(self):
        self.tag_release("1.0.0", "release")
        self.tag_release("1.0.1", "next release")
        self.install("1.0.1", applied=("1.0.0", "1.0.1"))
        self.assert_page("/packages/demo-app", "<strong>Zurück auf 1.0.0</strong>", "Konfiguration ändern")
        planned = self.post_form("/target/demo-app/plan/apply", version="1.0.0", form_name="back")
        self.assertEqual(planned.status_code, 200, planned.text)
        self.assert_contains(planned.text, "Zurück auf 1.0.0", "wieder auf 1.0.1 aktualisieren")
        self.assertNotIn("Sicherheitspunkt (interner Snapshot)", planned.text)

    def test_a_package_with_data_goes_back_by_restore_instead(self):
        for version in ("1.0.0", "1.0.1"):
            self.tag_release(version, f"release {version}", manifest=WITH_DATA.format(version=version))
        self.install("1.0.1", applied=("1.0.0", "1.0.1"))
        self.assert_page("/packages/demo-app", "Konfiguration ändern", Absent("Zurück auf"))

    def test_konfiguration_aendern_stays_while_an_update_is_offered(self):
        for version in ("1.0.0", "1.0.1"):
            self.tag_release(version, f"release {version}", manifest=WITH_INPUT.format(version=version))
        self.install("1.0.0", applied=("1.0.0",), values={"greeting": "hallo"})
        self.assert_page("/packages/demo-app", "Auf 1.0.1 aktualisieren", "Konfiguration ändern")
        # A rejected value is marked at the form it came from, not at the update form above it.
        rejected = self.post_form(
            "/target/demo-app/plan/apply", version="1.0.0", form_name="configure", input_greeting=""
        )
        self.assert_response(rejected, 400, 'id="configure-error"', Absent('id="apply-error"'))

    def test_the_way_back_is_planned_while_github_is_unreachable(self):
        self.enable_github_remote()
        for version in ("1.0.0", "1.0.1", "1.0.2"):
            self.tag_release(version, f"release {version}")
        self.install("1.0.1", applied=("1.0.0", "1.0.1"))
        with remote_git_fails(GitSyncError, "GitHub is unreachable"):
            back = self.post_form("/target/demo-app/plan/apply", version="1.0.0", form_name="back")
            ahead = self.post_form("/target/demo-app/plan/apply", version="1.0.2")
        self.assertEqual(back.status_code, 200, back.text)
        self.assertIn("Zurück auf 1.0.0", back.text)
        self.assertEqual(ahead.status_code, 404)  # a version that never ran here still needs GitHub

    def test_alle_pruefen_starts_although_one_installed_release_cannot_be_loaded(self):
        self.save_target(host="203.0.113.5", bootstrap_complete=True, apps=(release_ref("demo-app"),))
        started = []

        def start_stream(title, task, **_):
            started.append(title)
            return "started", 303

        with (
            mock.patch("vpsmith.platform.workspace.Workspace.installed_release", side_effect=GitSyncError("no tag")),
            mock.patch("vpsmith.studio.routes_target.start_stream", side_effect=start_stream),
        ):
            response = self.post_form("/target/validate-all")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(started, ["Alle Packages prüfen"])

    def test_dashboard_refresh_fetches_new_release_tags_and_keeps_tags_deleted_on_github(self):
        self.enable_github_remote()
        foreign = "vpsmith/demo-app/9.0.0"
        git("tag", foreign, cwd=self.bare)

        added = self.post_form("/project/github/status")

        self.assertEqual(added.get_json()["kind"], "clean")
        self.assertTrue(added.get_json()["tags_changed"])
        self.assertIn(foreign, git("tag", "--list", cwd=self.repo).stdout.splitlines())
        tag = "vpsmith/demo-app/1.0.0"
        self.tag_release("1.0.0", "release")
        git("tag", "--delete", tag, cwd=self.bare)  # for example a tag clean-up on GitHub
        deleted = self.post_form("/project/github/status")
        self.assertFalse(deleted.get_json()["tags_changed"])
        self.assertIn(tag, git("tag", "--list", cwd=self.repo).stdout.splitlines())
        installed = SimpleNamespace(id="demo-app", version="1.0.0", release_tag=tag, input_values={})
        with mock.patch(
            "vpsmith.platform.workspace.Workspace.installed", new_callable=mock.PropertyMock, return_value=(installed,)
        ):
            operable = self.client.get("/packages/demo-app")
            git("tag", "--delete", tag, cwd=self.repo)  # only a tag missing locally needs a repair
            detail = self.client.get("/packages/demo-app")
            listing = self.client.get("/packages")
        self.assertNotIn("Freigabe reparieren", operable.text)
        self.assert_response(detail, 200, "Freigabe reparieren", Absent("Erneut pushen"))
        self.assertNotIn('action="/project/release/demo-app/plan"', listing.text)

    def test_dashboard_refresh_serializes_close_and_rechecks_busy_state(self):
        self.enable_github_remote()
        refresh_started, release_refresh, close_sent, close_done, release_operation = (
            threading.Event() for _ in range(5)
        )
        results = {}
        token = self.csrf()
        registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]

        def slow_refresh(*_args, **_kwargs):
            refresh_started.set()
            release_refresh.wait(2)
            return GitStatus("main", 0, 0, False)

        def hold_operation(_emit, _stream_id):
            release_operation.wait(10)
            return SimpleNamespace(status="success")

        def post_status():
            results["status"] = self.post_from_second_client("/project/github/status", token)

        def close_project():
            close_sent.set()
            results["close"] = self.post_from_second_client("/projects/close", token)
            close_done.set()

        operation = None
        with mock.patch("vpsmith.studio.routes_target.fetch_status", side_effect=slow_refresh):
            status_thread = threading.Thread(target=post_status)
            close_thread = threading.Thread(target=close_project)
            status_thread.start()
            self.assertTrue(refresh_started.wait(2))
            close_thread.start()
            self.assertTrue(close_sent.wait(2))
            try:
                self.assertFalse(close_done.wait(0.1))
                session_id = self.app.config["VPSMITH_CONTAINERS"].current.session_id
                operation = registry.start("Test", hold_operation, session_id=session_id)
            finally:
                release_refresh.set()
                status_thread.join(2)
                close_thread.join(2)
                release_operation.set()
                if operation is not None:
                    list(registry.events(operation.id))
        self.assertEqual(results, {"status": 200, "close": 409})

    def test_form_fields_keep_checkboxes_compact_and_require_missing_secrets(self):
        template = self.app.jinja_env.from_string(
            '{% from "_macros.html" import input_fields, secret_fields %}'
            "{{ input_fields(inputs, {}) }}{{ secret_fields(secrets) }}"
        )
        html = template.render(
            inputs=[SimpleNamespace(id="enabled", type="boolean", label="Aktiv", default=False, help=None)],
            secrets=[{"spec": SimpleNamespace(id="token", label="Token", help=None), "required": True}],
        )
        self.assertIn('<label class="check"><input type="checkbox" name="input_enabled"', html)
        self.assertRegex(html, r'name="secret_token"[^>]*required')
        css = self.client.get("/static/studio.css").text
        # A checkbox never shrinks below 20px, next to any amount of text.
        self.assertIn('input[type="checkbox"],input[type="radio"]{width:1.25rem;height:1.25rem;margin:0;flex:none', css)
        self.assertIn(".check{display:grid;grid-template-columns:1.25rem 1fr;gap:.6rem;align-items:start", css)
        self.assertNotIn("check-line", css)


class LinkedDataDirectoryTests(StudioTestBase):
    """$HOME behind a symlink or a relative VPSMITH_DATA_DIR: paths resolved in one place must still agree."""

    def test_editor_history_works_through_a_symlinked_or_relative_data_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(fake_age_tools())
        (root / "real").mkdir()
        (root / "link").symlink_to(root / "real", target_is_directory=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(root)
        for index, data_dir in enumerate((root / "link" / "data", Path("relative-data"))):
            with self.subTest(data_dir=str(data_dir)):
                self.client = authorized_client(create_app(data_dir=data_dir, config={"TESTING": True}))
                self.new_project(f"linked{index}")
                self.post("/project/local", _csrf=self.csrf("/setup"))
                self.post("/packages/create", package_id="app1", kind="app", _csrf=self.csrf("/packages"))
                history = self.client.get("/editor/app1/module.yaml?format=json&history=1")
                self.assertEqual(history.status_code, 200, history.text[:200])
                self.assertEqual(len(history.get_json()["history"]), 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
