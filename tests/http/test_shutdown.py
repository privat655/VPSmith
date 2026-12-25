import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import StudioTestBase

from vpsmith.platform.containers import ContainerStore


class ShutdownTests(StudioTestBase):
    def setUp(self):
        self.app = self.build_app()
        self.post(
            "/projects/new",
            name="shutdown",
            password="synthetic password",
            password_confirm="synthetic password",
            password_loss="yes",
            _csrf=self.csrf(),
        )
        self.manager = self.app.config["VPSMITH_CONTAINERS"]
        self.workspace = self.manager.current.path

    def test_shutdown_waits_for_active_operation_and_blocks_new_posts(self):
        entered, release = threading.Event(), threading.Event()

        def task(emit, operation_id):
            entered.set()
            release.wait(5)
            (self.workspace / "finished").write_text("operation completed")
            self.manager.persist()
            return SimpleNamespace(status="success")

        self.app.config["VPSMITH_OPERATION_REGISTRY"].start("test", task, session_id=self.manager.current.session_id)
        self.assertTrue(entered.wait(5))
        shutdown = threading.Thread(target=self.app.extensions["vpsmith_shutdown"])
        shutdown.start()
        try:
            deadline = time.monotonic() + 5
            while not self.app.config.get("VPSMITH_STOPPING") and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.app.config.get("VPSMITH_STOPPING"))
            self.assertTrue(self.workspace.exists())
            self.assertEqual(self.post("/projects/close", _csrf=self.csrf()).status_code, 503)
        finally:
            release.set()
            shutdown.join(10)
        self.assertFalse(shutdown.is_alive())
        self.assertFalse(self.workspace.exists())
        reopened = self.manager.open("shutdown", "synthetic password")
        self.assertEqual((reopened.path / "finished").read_text(), "operation completed")

    def test_seal_failure_fails_shutdown_and_keeps_workspace(self):
        with (
            mock.patch.object(self.manager, "_persist", side_effect=OSError("synthetic failure")),
            self.assertLogs(self.app.logger, level="ERROR") as logs,
        ):
            self.assertFalse(self.app.extensions["vpsmith_shutdown"]())
        self.assertTrue(self.workspace.exists())
        self.assertIn("offers to reseal", "".join(logs.output))
        # Launcher and atexit both call shutdown; the outcome is decided once.
        self.assertFalse(self.app.extensions["vpsmith_shutdown"]())

    def test_deletion_failure_after_seal_fails_shutdown_without_an_unsealed_workspace(self):
        rmtree = shutil.rmtree

        def fail_workspace_removal(path, *args, **kwargs):
            if Path(path).name.startswith("vpsmith-deleted-"):
                raise OSError("synthetic deletion failure")
            return rmtree(path, *args, **kwargs)

        with (
            mock.patch("vpsmith.platform.containers.shutil.rmtree", side_effect=fail_workspace_removal),
            self.assertLogs(self.app.logger, level="ERROR"),
        ):
            self.assertFalse(self.app.extensions["vpsmith_shutdown"]())
        # The sealed workspace left open/ before its delete: nothing offers to reseal it over the container.
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.manager.unsealed, ())
        self.assertIsNone(self.manager.current)
        scratch = list(self.manager.data_dir.glob("vpsmith-deleted-*"))
        self.assertEqual(len(scratch), 1)
        ContainerStore(self.manager.data_dir)  # the next start removes the leftover
        self.assertFalse(scratch[0].exists())

    def test_successful_shutdown_reports_sealed(self):
        self.assertTrue(self.app.extensions["vpsmith_shutdown"]())
        self.assertFalse(self.workspace.exists())
