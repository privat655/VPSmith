import io
import json
import re
import tarfile
from pathlib import Path
from unittest import mock

from support import StudioTestBase, authorized_client

from vpsmith.platform.containers import ContainerError

PASSWORD = "correct horse battery staple"
MAGIC = b"VPSMITH-FAKE-AGE-1\n"

MANIFEST = {
    "schema": 3,
    "package_id": "demo-app",
    "package_version": "1.0.0",
    "release_tag": "vpsmith/demo-app/1.0.0",
    "release_commit": "a" * 40,
    "kind": "app",
    "inputs": {},
    "persistent_paths": ["/srv/demo/data"],
    "created_at": "2026-08-31T10:00:00+00:00",
    "cause": "update",
}


def write_snapshot(artifact: Path):
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / "snapshot.tar"
        with tarfile.open(plain, "w:") as opened:
            payload = json.dumps(MANIFEST).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            opened.addfile(info, io.BytesIO(payload))
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(MAGIC + b"0" * 64 + b"\n" + plain.read_bytes())
        index = artifact.parents[3] / "open" / artifact.parents[1].name / "snapshot-index"
        index.mkdir(parents=True, exist_ok=True)
        (index / (artifact.name + ".manifest.json")).write_text(json.dumps(MANIFEST) + "\n", encoding="utf-8")


class RestorePlanTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.post(
            "/projects/new",
            name="snap",
            password=PASSWORD,
            password_confirm=PASSWORD,
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.internal = Path(self.app.config["VPSMITH_DATA_DIR"]) / "backups" / "snap" / "internal"
        write_snapshot(self.internal / "demo-app-1.0.0-test.tar.age")

    def test_restore_plan_is_manifest_driven_and_blocks_uninstalled_package(self):
        response = self.post(
            "/internal-snapshots/restore/plan", snapshot="demo-app-1.0.0-test.tar.age", _csrf=self.csrf()
        )
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("Restore blockiert", page)
        self.assertIn("nicht installiert", page)
        self.assertIn("demo-app", page)
        self.assertIn("/srv/demo/data", page)
        self.assertIn("Kein Merge", page)
        self.assertIn("<tr><th>Rückweg</th><td>—</td></tr>", page)  # a blocked restore promises no way back
        self.assertNotIn("Replace-Restore bestätigen", page)

    def test_restore_plan_rejects_path_tricks(self):
        response = self.post("/internal-snapshots/restore/plan", snapshot="../escape.tar.age", _csrf=self.csrf())
        self.assertEqual(response.status_code, 400)

    def test_backup_listing_does_not_decrypt_snapshot_artifacts(self):
        invoked = len(self._age._invoked)
        response = self.client.get("/project-backups")
        self.assertEqual(response.status_code, 200)
        self.assertIn("demo-app", response.get_data(as_text=True))
        self.assertEqual(len(self._age._invoked), invoked)

    def test_blocked_export_reports_the_cause_and_keeps_the_missing_b2_marker(self):
        project = self.app.config["VPSMITH_CONTAINERS"].current.path
        hooks = project / "repo" / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-checkout").write_text("#!/bin/sh\n", encoding="utf-8")
        response = self.post("/project-backups/export", _csrf=self.csrf())
        self.assertEqual(response.status_code, 400)
        self.assertIn("Export der Projektdatei blockiert", response.get_data(as_text=True))
        self.assertFalse((project / "b2-exported-at").exists())

    def _import_into_a_fresh_studio(self):
        """The upload of this project's exported file to a second Studio, sent when the returned call runs."""
        artifact = self.post("/project-backups/export", _csrf=self.csrf()).get_data()
        self.post("/projects/close", _csrf=self.csrf())
        self.app2 = self.build_app()
        client2 = authorized_client(self.app2)
        csrf = re.search(r'name="_csrf" value="([^"]+)"', client2.get("/").get_data(as_text=True)).group(1)
        data = {"artifact": (io.BytesIO(artifact), "snap-B2.vpsmith.age"), "password": PASSWORD, "_csrf": csrf}
        return lambda: client2.post("/project-backups/import", data=data, headers={"Origin": "http://localhost"})

    def test_import_opens_the_project_in_one_step(self):
        response = self._import_into_a_fresh_studio()()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/setup")  # no target yet: the project continues there
        self.assertEqual(self.app2.config["VPSMITH_CONTAINERS"].current.name, "snap")

    def test_an_imported_project_that_does_not_open_stays_listed_with_the_cause(self):
        upload = self._import_into_a_fresh_studio()
        store = self.app2.config["VPSMITH_CONTAINERS"]
        with mock.patch.object(store, "open", side_effect=ContainerError("Migration fehlgeschlagen.")):
            response = upload()
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn("Die Projektdatei ist importiert, ließ sich aber nicht öffnen: Migration fehlgeschlagen.", page)
        self.assertIn('name="name" value="snap"', page)
        self.assertIsNone(store.current)

    def test_the_start_page_of_an_open_project_says_where_import_and_create_are(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Schließe zuerst dieses Projekt.", page)
        self.assertNotIn("Importieren und öffnen", page)

    def test_deleting_a_safety_point_needs_confirmation(self):
        artifact = self.internal / "demo-app-1.0.0-test.tar.age"
        unconfirmed = self.post("/project-backups/delete-snapshot", snapshot=artifact.name, _csrf=self.csrf())
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertTrue(artifact.is_file())
        response = self.post(
            "/project-backups/delete-snapshot", snapshot=artifact.name, confirmed="yes", _csrf=self.csrf()
        )
        self.assertEqual(response.headers["Location"], "/project-backups?done=snapshot-deleted")
        self.assertFalse(artifact.exists())
        page = self.client.get(response.headers["Location"]).get_data(as_text=True)
        self.assertIn("Sicherheitspunkt gelöscht.", page)
        self.assertIn("Noch keine Sicherheitspunkte.", page)
        missing = self.post(
            "/project-backups/delete-snapshot", snapshot="../x.tar.age", confirmed="yes", _csrf=self.csrf()
        )
        self.assertEqual(missing.status_code, 400)

    def test_a_safety_point_of_another_project_is_listed_as_unreadable(self):
        (self.internal / "core-1.0.0-foreign.tar.age").write_bytes(b"encrypted to another project key")
        page = self.client.get("/project-backups").get_data(as_text=True)
        self.assertIn("core-1.0.0-foreign.tar.age", page)
        self.assertIn("nicht lesbar", page)
        self.assertIn("demo-app", page)

    def test_import_over_an_existing_project_needs_the_replace_choice(self):
        artifact = self.post("/project-backups/export", _csrf=self.csrf()).get_data()
        self.post("/projects/close", _csrf=self.csrf())

        def upload(**form):
            data = {"artifact": (io.BytesIO(artifact), "snap.vpsmith.age"), "password": PASSWORD, **form}
            return self.client.post(
                "/project-backups/import", data={**data, "_csrf": self.csrf()}, headers={"Origin": "http://localhost"}
            )

        refused = upload()
        self.assertEqual(refused.status_code, 400)
        self.assertIn("Vorhandenes Projekt ersetzen", refused.get_data(as_text=True))
        self.assertEqual(upload(replace="yes").status_code, 302)
        replaced = Path(self.app.config["VPSMITH_DATA_DIR"]) / "replaced"
        self.assertEqual(len(list(replaced.iterdir())), 1)
        self.assertTrue((self.internal / "demo-app-1.0.0-test.tar.age").is_file())  # safety points stay


if __name__ == "__main__":
    import unittest

    unittest.main()
