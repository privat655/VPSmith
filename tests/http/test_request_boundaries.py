"""Request boundaries around the open project: start tickets, locked page renders, cancellation,
sealing after operations, B2 delivery and form size."""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from support import StudioTestBase

from vpsmith.platform.containers import ContainerError
from vpsmith.platform.tools import run
from vpsmith.platform.workflows import Outcome
from vpsmith.studio.common import start_stream

PASSWORD = "correct horse battery staple"
TICKET = "t" * 32


class RequestBoundaryTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.store = self.app.config["VPSMITH_CONTAINERS"]
        self.registry = self.app.config["VPSMITH_OPERATION_REGISTRY"]

    def open_project(self):
        response = self.post(
            "/projects/new",
            name="alpha",
            password=PASSWORD,
            password_confirm=PASSWORD,
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))

    def finished(self, operation):
        with operation.condition:
            self.assertTrue(operation.condition.wait_for(lambda: operation.status != "running", timeout=20))
        return operation

    def test_start_ticket_opens_studio_once_and_only_while_fresh(self):
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.dict(os.environ, {"VPSMITH_ACCESS_FILE": str(runtime / "access")}):
            app = self.build_app()
        ticket = runtime / "ticket"
        ticket.write_text(TICKET + "\n")
        self.assertEqual(app.test_client().get("/?access=" + "x" * 32).status_code, 403)
        self.assertTrue(ticket.exists(), "a wrong guess must not burn the real ticket")
        opened = app.test_client().get("/?access=" + TICKET)
        self.assertEqual(opened.status_code, 302)
        self.assertIn(app.config["VPSMITH_ACCESS_KEY"], opened.headers["Set-Cookie"])
        self.assertFalse(ticket.exists())
        self.assertEqual(app.test_client().get("/?access=" + TICKET).status_code, 403)  # replayed link
        ticket.write_text(TICKET + "\n")
        os.utime(ticket, (time.time() - 600,) * 2)
        self.assertEqual(app.test_client().get("/?access=" + TICKET).status_code, 403)  # stale ticket

    def test_start_ticket_from_a_different_local_user_opens_nothing_and_stays(self):
        from vpsmith.studio import guards

        runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.dict(os.environ, {"VPSMITH_ACCESS_FILE": str(runtime / "access")}):
            app = self.build_app()
        ticket, sockets = runtime / "ticket", runtime / "tcp"
        self.enterContext(mock.patch.object(guards, "TCP_SOCKETS", sockets))
        # A row of /proc/net/tcp: the client socket 127.0.0.1:50000, the server port, and the user that owns the socket.
        row = (
            "   0: 0100007F:C350 0100007F:{port:04X} 01 00000000:00000000 00:00000000 00000000 {uid:5d}        0 0 1\n"
        )

        def offered_by(*owners):
            """The status of the ticket link over a client socket that the kernel lists for each (user, server port)."""
            ticket.write_text(TICKET + "\n")
            sockets.write_text("header\n" + "".join(row.format(uid=uid, port=port) for uid, port in owners))
            client = {"REMOTE_ADDR": "127.0.0.1", "REMOTE_PORT": "50000"}  # the test client asks port 80
            return app.test_client().get("/?access=" + TICKET, environ_base=client).status_code

        me, other = os.getuid(), os.getuid() + 1
        self.assertEqual(offered_by((other, 80)), 403)
        self.assertTrue(ticket.exists(), "the ticket stays for the browser of the user that started Studio")
        # The user of Studio, root, a socket of the other user to a different server, and a client that is not listed.
        for owners in ([(me, 80)], [(0, 80)], [(other, 8080), (me, 80)], []):
            with self.subTest(owners=owners):
                self.assertEqual(offered_by(*owners), 302)
                self.assertFalse(ticket.exists())

    def test_non_ascii_access_values_are_rejected_without_project_context(self):
        self.open_project()
        for response in (
            self.app.test_client().get("/?access=%C3%A4"),
            self.app.test_client().get("/", headers={"Cookie": "vpsmith_access=%C3%A4"}),
        ):
            self.assertEqual((response.status_code, response.mimetype), (403, "text/plain"))
            self.assertNotIn("alpha", response.get_data(as_text=True))

    def test_page_renders_wait_for_the_project_lock_that_sealing_holds(self):
        self.open_project()
        rendered = threading.Event()
        thread = threading.Thread(target=lambda: (self.client.get("/settings"), rendered.set()))
        with self.store.request_lock():
            thread.start()
            self.assertFalse(rendered.wait(0.5), "a page render ran while the project was being sealed")
        self.assertTrue(rendered.wait(10))
        thread.join()

    def test_running_operation_can_be_cancelled_while_other_posts_stay_locked(self):
        self.open_project()
        started = threading.Event()

        def task(emit, operation_id):
            def output(line):
                started.set()
                emit(line)

            command = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"]
            return run(command, output_callback=output)

        operation = self.registry.start("Hängt", task, session_id=self.store.current.session_id)
        self.assertTrue(started.wait(10))
        csrf = self.csrf()
        self.assertEqual(self.post("/projects/close", _csrf=csrf).status_code, 409)
        response = self.post(f"/operations/{operation.id}/cancel", _csrf=csrf)
        self.assertEqual((response.status_code, response.headers["Location"]), (303, f"/operations/{operation.id}"))
        self.assertEqual(self.finished(operation).status, "failed")

    def test_failed_seal_keeps_the_operation_result_and_warns(self):
        self.open_project()
        with (
            self.app.test_request_context("/"),
            mock.patch.object(self.store, "persist", side_effect=ContainerError("disk full")),
        ):
            response = start_stream("Prüfen", lambda emit: Outcome("success"))
            self.assertEqual(response.status_code, 303)
            operation = self.finished(self.registry.get(response.headers["Location"].rsplit("/", 1)[1]))
        self.assertEqual(operation.status, "success")
        self.assertIn("could not encrypt", operation.result.warning)

    def test_aborted_b2_download_keeps_the_missing_b2_reminder(self):
        self.open_project()
        marker = self.store.current.path / "b2-exported-at"
        aborted = self.client.post(
            "/project-backups/export", data={"_csrf": self.csrf()}, headers={"Origin": "http://localhost"}
        )
        next(iter(aborted.response))
        aborted.close()
        self.assertFalse(marker.exists())
        complete = self.post("/project-backups/export", _csrf=self.csrf())
        self.assertGreater(len(complete.get_data()), 0)
        complete.close()
        self.assertTrue(marker.is_file())

    def test_oversized_form_field_gets_a_clear_message(self):
        # The editor saves with FormData (multipart), where the per-field limit applies.
        response = self.client.post(
            "/projects/new",
            data={"name": "x" * (5 * 1024 * 1024), "_csrf": self.csrf()},
            content_type="multipart/form-data",
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(response.status_code, 413)
        self.assertIn("4 MiB", response.get_data(as_text=True))
