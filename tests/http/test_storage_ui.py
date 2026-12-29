import json
import re
import shutil
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

from external_support import KEY, Bucket, FakeStore
from support import PASSWORD, StudioTestBase
from test_backups_ui import MANIFEST, write_snapshot

from vpsmith.platform.external import BACKUP_PASSWORD_SECRET
from vpsmith.platform.secrets import _load_secret_map
from vpsmith.platform.state import load_state

ACCESS = {"provider": "Backblaze B2", "endpoint": "https://one.example/", "bucket": "bucket-one", "key_id": "id"}
STORES = (
    "vpsmith.platform.workspace.ExternalStore",
    "vpsmith.platform.project_copies.ExternalStore",
    "vpsmith.studio.routes_storage.ExternalStore",
    "vpsmith.studio.routes_found.ExternalStore",
)


class StorageTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.buckets = {"one.example": Bucket(), "two.example": Bucket()}
        self.first = self.buckets["one.example"]
        store = lambda access: FakeStore(access, self.buckets[access.storage.endpoint])  # noqa: E731
        for name in STORES:
            self.enterContext(mock.patch(name, store))
        self.new_project("alpha")

    @property
    def containers(self):
        return self.app.config["VPSMITH_CONTAINERS"]

    @property
    def settings(self):
        return load_state(self.containers.current.path).storage

    def connect(self, **values):
        fields = {**ACCESS, "secret_key": KEY, **values}
        return self.post("/storage/connect", _csrf=self.csrf(), **fields)

    def choose(self, **fields):
        """The review page of the settings."""
        return self.post("/storage/plan", _csrf=self.csrf(), update_keep="3", manual_keep="10", **fields)

    def confirm(self, page, **fields):
        token = re.search(r'name="plan_token" value="([^"]+)"', page)[1]
        return self.post("/storage/confirm", _csrf=self.csrf(), plan_token=token, **fields)

    def test_a_storage_is_saved_only_after_its_test(self):
        for values, message in (
            ({"secret_key": "wrong"}, "hat den Zugriff abgelehnt"),
            ({"secret_key": ""}, "Trage die Schlüssel-ID und den Schlüssel ein."),
            ({"bucket": "a/b"}, "Der Bucket-Name ist ungültig."),
        ):
            with self.subTest(values=values):
                self.assert_response(self.connect(**values), 400, message)
                self.assertEqual(self.settings.storages, ())
        self.assertEqual(self.connect().status_code, 302)
        (storage,) = self.settings.storages
        self.assertEqual((storage.id, storage.endpoint, storage.bucket), ("s1", "one.example", "bucket-one"))
        self.assertEqual(self.first.opened, {"alpha"})
        page = self.client.get("/storage/connect?storage=s1").get_data(as_text=True)
        self.assertNotIn(KEY, page)
        self.assertNotIn(KEY, (self.containers.current.path / "state.json").read_text())

    def test_a_second_storage_must_be_a_different_bucket_and_there_is_no_third(self):
        self.connect()
        self.assert_response(self.connect(), 400, "Diesen Bucket nutzt das Projekt schon")
        self.assertEqual(self.connect(endpoint="two.example", provider="Hetzner").status_code, 302)
        self.assertEqual([storage.id for storage in self.settings.storages], ["s1", "s2"])
        self.assertEqual(self.connect(endpoint="two.example", bucket="bucket-two").status_code, 409)

    def test_the_key_can_stay_when_the_access_changes(self):
        self.connect()
        self.assertEqual(self.connect(storage="s1", secret_key="", provider="Hetzner").status_code, 302)
        self.assertEqual(self.settings.storages[0].name, "Hetzner")
        self.assertEqual(self.connect(storage="s1", secret_key="", key_id="other").status_code, 400)

    def test_a_different_bucket_counts_only_after_its_test(self):
        self.connect()
        self.external_backup()
        self.buckets["two.example"].foreign = True  # the bucket has a repository of a different project
        rejected = self.connect(storage="s1", endpoint="two.example", secret_key=KEY, key_id="other")
        self.assert_response(rejected, 400, "Nimm einen anderen Bucket.")
        self.assert_page("/storage/connect?storage=s1", 'name="key_id" value="id"')  # the old access still works
        self.buckets["two.example"].foreign = False
        self.connect(storage="s1", endpoint="two.example", key_id="other")
        self.assertNotIn("demo-app-1.0.0-outside", self.client.get("/project-backups").get_data(as_text=True))

    def test_nothing_changes_before_the_confirmation(self):
        self.connect()
        before = self.settings
        page = self.choose(manual_s1="yes", update_local="yes", project_s1="yes").get_data(as_text=True)
        self.assert_contains(page, "Das ändert sich", "Backblaze B2, letzte 10 je Package", "noch 30 Tage")
        self.assertEqual((self.settings, self.first.files), (before, {}))
        self.assertEqual(self.confirm(page).status_code, 302)
        self.assertEqual((self.settings.manual.local, self.settings.manual.storages), (False, ("s1",)))
        self.assertEqual(self.settings.update.keep, 3)
        self.assertEqual(len(self.first.files), 1)  # the project file is there at once
        self.assert_page("/project-backups", "Manuell: Backblaze B2, letzte 10.", "Kopie bei Backblaze B2, heute")
        self.assertEqual(self.confirm(page).status_code, 409)

    def test_each_kind_of_backup_needs_a_place(self):
        self.connect()
        self.assert_response(self.choose(manual_s1="yes"), 400, "mindestens einen Ort")

    def test_the_review_names_the_backups_that_go_or_stay_here(self):
        self.connect()
        internal = self.containers.current.backups / "internal"
        for number in range(4):
            write_snapshot(internal / f"demo-app-1.0.0-{number}.tar.age")
        page = self.choose(update_s1="yes", manual_s1="yes").get_data(as_text=True)
        self.assert_contains(page, "löscht Studio bei der nächsten Sicherung", "liegen noch 4 Sicherungen")
        self.confirm(page, old_backups="replace")
        self.assertTrue(self.settings.replace_local)
        self.assertEqual(len(list(internal.iterdir())), 4)

    def test_a_storage_that_is_disconnected_leaves_a_place_for_each_backup(self):
        self.connect()
        self.confirm(self.choose(update_s1="yes", manual_s1="yes", project_s1="yes").get_data(as_text=True))
        self.assertEqual(self.post("/storage/remove", _csrf=self.csrf(), storage="s1").status_code, 400)
        self.post("/storage/remove", _csrf=self.csrf(), storage="s1", confirmed="yes")
        self.assertEqual((self.settings.storages, self.settings.project_file), ((), ()))
        self.assertTrue(self.settings.update.local and self.settings.manual.local)
        stored = _load_secret_map(self.containers.current.path)
        self.assertEqual(list(stored), [BACKUP_PASSWORD_SECRET])  # a new connection needs it for the old backups

    def external_backup(self):
        """A backup that only the storage has."""
        name = "demo-app-1.0.0-outside.tar.age"
        copy = {"snapshot": "a" * 32, "size": 41_000_000_000, "manifest": MANIFEST}
        index = {"storages": {"s1": {name: copy}}, "deleted": {}}
        (self.containers.current.path / "external.json").write_text(json.dumps(index))
        self.first.snapshots.append({"id": "a" * 32, "tags": []})
        return name

    def test_an_external_backup_is_listed_deleted_and_brought_back(self):
        self.connect()
        name = self.external_backup()
        self.assert_page("/project-backups", "41,0 GB", "Backblaze B2", name)
        self.post("/project-backups/delete-snapshot", _csrf=self.csrf(), snapshot=name, confirmed="yes")
        self.assert_page("/project-backups", "Gelöscht", "wiederherstellbar bis", "Löschen rückgängig machen")
        self.assertEqual(len(self.first.snapshots), 1)
        self.post("/project-backups/undelete-snapshot", _csrf=self.csrf(), snapshot=name)
        self.assertNotIn("Löschen rückgängig machen", self.client.get("/project-backups").get_data(as_text=True))
        self.assertEqual(
            self.post("/project-backups/undelete-snapshot", _csrf=self.csrf(), snapshot="other").status_code, 404
        )

    def test_a_storage_without_an_answer_says_so_at_a_deletion(self):
        self.connect()
        name = self.external_backup()
        page = self.choose(update_s1="yes", manual_s1="yes", keep_deleted_days="0").get_data(as_text=True)
        self.confirm(page)
        self.first.offline = True
        deleted = self.post("/project-backups/delete-snapshot", _csrf=self.csrf(), snapshot=name, confirmed="yes")
        self.assert_response(deleted, 400, "Backblaze B2 ist nicht erreichbar.")
        self.assert_page("/project-backups", name)

    def find(self, **values):
        return self.post("/projects/external", _csrf=self.csrf(), **{**ACCESS, "secret_key": KEY, **values})

    def test_a_new_computer_gets_the_project_from_the_storage(self):
        self.connect()
        self.confirm(self.choose(update_s1="yes", manual_s1="yes", project_s1="yes").get_data(as_text=True))
        self.assertEqual(self.find().status_code, 409)  # a project is open
        self.post("/projects/close", _csrf=self.csrf())
        shutil.rmtree(self.containers.projects_dir)
        shutil.rmtree(self.containers.backups_root)
        self.assert_response(self.find(secret_key="wrong"), 400, "hat den Zugriff abgelehnt")
        page = self.find().get_data(as_text=True)
        self.assert_contains(page, "Gefundene Projekte", "alpha")
        self.assertNotIn(KEY, page)
        token = re.search(r'name="token" value="([^"]+)"', page)[1]
        fields = {"token": token, "project": "alpha"}
        wrong = self.post("/projects/external/open", _csrf=self.csrf(), password="wrong password 1", **fields)
        self.assert_response(wrong, 400, "Falsches Passwort")
        self.assertEqual(
            self.post("/projects/external/open", _csrf=self.csrf(), password=PASSWORD, **fields).status_code, 302
        )
        self.assertEqual(self.settings.storages[0].bucket, "bucket-one")
        self.post("/projects/close", _csrf=self.csrf())
        again = self.post("/projects/external/open", _csrf=self.csrf(), password=PASSWORD, **fields)
        self.assertEqual(again.status_code, 409)  # the access does not stay in memory

    def test_a_bucket_without_a_project_file_says_so(self):
        self.post("/projects/close", _csrf=self.csrf())
        self.assert_response(self.find(), 400, "In diesem Bucket liegt keine Projektdatei.")
