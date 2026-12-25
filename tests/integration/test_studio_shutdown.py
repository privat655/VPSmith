import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from vpsmith.platform.containers import ContainerStore

# This code adds only the test operations and the fault. The two real launchers and age do not change.
SITECUSTOMIZE = """
import os, time
from pathlib import Path
from types import SimpleNamespace
import vpsmith.studio as studio
from vpsmith.studio.common import start_stream
create_app = studio.create_app
def instrumented(*args, **kwargs):
    app = create_app(*args, **kwargs)
    manager = app.config["VPSMITH_CONTAINERS"]
    control = Path(os.environ["VPSMITH_DATA_DIR"]).parent
    pack = manager._pack
    def failing_pack(*args, **kwargs):
        if (control / "fail-persist").exists():
            raise OSError("synthetic persistence failure")
        return pack(*args, **kwargs)
    manager._pack = failing_pack
    @app.post("/test-operation")
    def test_operation():
        def task(emit):
            (control / "started").touch()
            while not (control / "release").exists():
                time.sleep(0.05)
            (manager.current.path / "shutdown-marker").write_text("operation completed")
            return SimpleNamespace(status="success")
        return start_stream("synthetic shutdown operation", task)
    @app.post("/test-hanging-operation")
    def test_hanging_operation():
        from vpsmith.platform.tools import run
        def task(emit):
            (control / "started").touch()
            run(["sleep", "300"], output_callback=emit)
            (manager.current.path / "shutdown-marker").write_text("operation completed")
            return SimpleNamespace(status="success")
        return start_stream("synthetic hanging operation", task)
    return app
studio.create_app = instrumented
"""


@dataclass(frozen=True)
class Session:
    """The address of the Studio under test, and the access cookie and the CSRF token of its session."""

    base: str
    cookie: str
    csrf: str

    def post(self, path, form, timeout):
        """Send the form with the CSRF token, and make sure that Studio answers with 200."""
        request = Request(
            self.base + path,
            data=urlencode({**form, "_csrf": self.csrf}).encode(),
            headers={"Origin": self.base, "Cookie": self.cookie},
        )
        with urlopen(request, timeout=timeout) as response:
            assert response.status == 200


def launcher_command(launcher, port):
    """The command of the launcher: `python -m vpsmith` or `flask run`."""
    if launcher == "module":
        return [sys.executable, "-m", "vpsmith"]
    return [
        sys.executable,
        "-m",
        "flask",
        "--app",
        "vpsmith.studio:create_app",
        "run",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-reload",
    ]


def fail_on_exit_or_deadline(server, log, deadline):
    """Stop the test with the log of Studio if Studio stopped or if the time is over."""
    if server.poll() is not None or time.monotonic() > deadline:
        log.seek(0)
        pytest.fail(log.read())


def connect(server, log, base):
    """Wait at most 15 seconds for the start page, and return the session of the access link."""
    deadline = time.monotonic() + 15
    while True:
        log.seek(0)
        link = re.search(r"access link: (/\?access=\S+)", log.read())
        try:
            if link is None:
                raise URLError("access link not printed yet")
            cookie = "vpsmith_access=" + link[1].split("=", 1)[1]
            with urlopen(Request(base, headers={"Cookie": cookie}), timeout=1) as response:
                html = response.read().decode()
            break
        except URLError:
            fail_on_exit_or_deadline(server, log, deadline)
            time.sleep(0.05)
    return Session(base, cookie, re.search(r'name="_csrf" value="([^"]+)"', html)[1])


def start_operation(session, control, mode):
    """Start the test operation of the mode, and wait at most 5 seconds until it starts."""
    session.post("/test-operation" if mode == "active" else "/test-hanging-operation", {}, timeout=10)
    deadline = time.monotonic() + 5
    while not (control / "started").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (control / "started").exists()


def cancel_operation(server, stop_signal):
    """Send the stop signal again until the command of the operation stops, for at most 20 seconds."""

    def hanging():  # the command of the operation, a child process of Studio
        return subprocess.run(["pgrep", "-P", str(server.pid), "-x", "sleep"], capture_output=True).returncode == 0

    deadline = time.monotonic() + 20
    # A further signal cancels the operation that the stop waits for. Send no signal after the command stops.
    # After the seal, the exit of the interpreter sets the default signal handlers again.
    while hanging() and time.monotonic() < deadline:
        server.send_signal(stop_signal)
        time.sleep(1)
    assert not hanging()


@pytest.mark.parametrize("launcher", ["module", "flask"])
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("mode", ["idle", "active", "persist-failure", "cancel"])
def test_graceful_launcher_exit_seals_real_project(tmp_path, launcher, stop_signal, mode):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    data_dir = tmp_path / "data"
    env = {
        **os.environ,
        "VPSMITH_DATA_DIR": str(data_dir),
        "VPSMITH_PORT": str(port),
        "FLASK_DEBUG": "0",
    }
    (tmp_path / "sitecustomize.py").write_text(SITECUSTOMIZE)
    env["PYTHONPATH"] = str(tmp_path) + os.pathsep + os.path.abspath("src")
    command = launcher_command(launcher, port)
    base = f"http://127.0.0.1:{port}"
    with (tmp_path / "server.log").open("w+") as log:
        server = subprocess.Popen(command, env=env, stdout=log, stderr=log)
        try:
            session = connect(server, log, base)
            form = dict(
                name="shutdown",
                password="synthetic password",
                password_confirm="synthetic password",
                password_loss="yes",
            )
            session.post("/projects/new", form, timeout=30)
            workspace = data_dir / "open/shutdown"
            # This unpersisted value must survive sealing, not just workspace deletion.
            (workspace / "shutdown-marker").write_text("latest open state")
            if mode in {"active", "cancel"}:
                start_operation(session, tmp_path, mode)
            elif mode == "persist-failure":
                (tmp_path / "fail-persist").touch()
            server.send_signal(stop_signal)
            if mode in {"active", "cancel"}:
                time.sleep(0.2)
                assert server.poll() is None  # the stop waits for the running operation
            if mode == "active":
                (tmp_path / "release").touch()
            elif mode == "cancel":
                cancel_operation(server, stop_signal)
            code = server.wait(timeout=30)
            if mode == "persist-failure":
                # The module launcher is the deployed one: a failed seal must be a failed stop.
                assert code == (1 if launcher == "module" else 0)
                assert (workspace / "shutdown-marker").read_text() == "latest open state"
                log.seek(0)
                assert "offers to reseal" in log.read()
                assert ContainerStore(data_dir).unsealed == ("shutdown",)
                return
            assert code == 0
            assert not workspace.exists()
            manager = ContainerStore(data_dir)
            opened = manager.open("shutdown", "synthetic password")
            assert (opened.path / "shutdown-marker").read_text() == (
                "operation completed" if mode == "active" else "latest open state"
            )
            manager.close()
        finally:
            if server.poll() is None:
                server.kill()
                server.wait()
