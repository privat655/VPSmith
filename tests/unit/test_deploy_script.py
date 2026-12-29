"""Lifecycle contract of deploy/vpsmith against stub tools in an isolated HOME.

Only bash, tar and coreutils run for real; system packages, Git, the venv and Studio itself are stubs,
so no network and no station tool is needed. The real lifecycle is a manual station check.
"""

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "vpsmith"
VERSION = re.search(r'^version = "(.*)"$', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0") $1" in
  "dpkg-query -W") grep -qx "$3" "$STUB_STATE/missing" 2>/dev/null || printf 'install ok installed' ;;
  "dpkg --print-architecture") echo amd64 ;;
  "git -C")
    case "$3" in
      status) cat "$STUB_STATE/dirty" 2>/dev/null ;;
      tag) cat "$STUB_STATE/tag" 2>/dev/null ;;
      describe) echo 1234abc-dirty ;;
    esac ;;
esac
exit 0
"""
# python3 creates a venv whose tools all are VENV_TOOL; anything else is the real interpreter.
PYTHON3 = """#!/bin/sh
if [ "$1 $2" = "-m venv" ]; then
  mkdir -p "$3/bin"
  for tool in python pip ansible-galaxy ansible-playbook ansible-doc; do ln -s "$STUB_VENV_TOOL" "$3/bin/$tool"; done
  exit 0
fi
exec /usr/bin/python3 "$@"
"""
VENV_TOOL = """#!/bin/sh
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$1" in
  -m) [ "$2" != vpsmith ] || exec "$STUB_STUDIO" "$@" ;;
  -c) case "$2" in *importlib*) echo 2.20.10 ;; esac ;;
  collection) case "$*" in *"$(cat "$STUB_STATE/galaxy-down" 2>/dev/null || echo galaxy-is-up)"*) exit 1 ;; esac ;;
esac
exit 0
"""
STUDIO = """#!/usr/bin/env python3
import fcntl, os, signal, socket, sys
lock = open(os.path.join(os.environ["VPSMITH_DATA_DIR"], "studio.lock"), "a"); fcntl.flock(lock, fcntl.LOCK_EX)
sock = socket.socket(); sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", int(os.environ["VPSMITH_PORT"]))); sock.listen(4)
open(os.environ["VPSMITH_ACCESS_FILE"], "w").write("/?access=n\\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    conn, _ = sock.accept()
    for line in conn.makefile("rb"):  # the whole request: closing with unread lines resets the connection
        if line == b"\\r\\n": break
    conn.sendall(b"HTTP/1.0 403 Forbidden\\r\\n\\r\\n"); conn.close()
"""
STATION_TOOLS = ("dpkg-query", "dpkg", "sudo", "xdg-open", "git", "gh", "age", "age-keygen", "ssh", "ssh-keygen")
STATION_TOOLS += ("script", "zstd", "restic", "rclone")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DeployScriptTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, self.state, stubs = root / "home", root / "state", root / "stubs"
        for path in (self.home, self.state, stubs, root / "run"):
            path.mkdir()
        scripts = {tool: STUB for tool in STATION_TOOLS}
        scripts.update({"python3": PYTHON3, "venv-tool": VENV_TOOL, "studio": STUDIO})
        for name, text in scripts.items():
            (stubs / name).write_text(text)
            (stubs / name).chmod(0o755)
        (self.state / "tag").write_text(f"v{VERSION}\n")
        self.port = free_port()
        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "STUB_LOG": str(root / "calls"),
            "STUB_STATE": str(self.state),
            "STUB_STUDIO": str(stubs / "studio"),
            "STUB_VENV_TOOL": str(stubs / "venv-tool"),
            "VPSMITH_PORT": str(self.port),
        }
        self.calls = root / "calls"
        self.data = self.home / ".local/share/vpsmith"
        self.app = self.home / ".local/share/vpsmith-app"
        self.launcher = self.home / ".local/bin/vpsmith"
        # The checkout under test: the station checks read the real host, the lifecycle starts after them.
        self.checkout = self.home / "checkout-vpsmith"
        text = SCRIPT.read_text().replace("    check_host\n", "")
        self.checkout.write_text(text.replace('src=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)', f"src={ROOT}"))

    def tearDown(self):
        if self.launcher.exists():
            self.run_script("stop", script=self.launcher)

    def run_script(self, *args, script=None, env=None):
        return subprocess.run(
            ["bash", str(script or self.checkout), *args],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def installed(self, *args, env=None):
        return self.run_script(*args, script=self.launcher, env=env)

    def install(self, *args):
        result = self.run_script("install", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Installed VPSmith", result.stdout)
        return self.current()

    def update(self, *args, env=None):
        result = self.run_script("update", *args, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def installed_ok(self, *args, env=None):
        result = self.installed(*args, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def current(self) -> Path:
        return (self.app / "current").resolve()

    def write_project(self, name, content):
        (self.data / "projects").mkdir(parents=True, exist_ok=True)
        (self.data / "projects" / f"{name}.vpsmith.age").write_text(content)

    def assert_refused(self, result, *parts):
        """The command stops with the exit code 1. Its error output has each part."""
        self.assertEqual(result.returncode, 1)
        for part in parts:
            self.assertIn(part, result.stderr)

    def assert_cancelled(self, result, message, version):
        """The command stops with the exit code 1 and the message. The current version stays `version`."""
        self.assert_refused(result, message)
        self.assertEqual(self.current(), version)

    def test_install_builds_a_pinned_version_in_place_and_a_launcher(self):
        version = self.install()
        self.assertEqual(version.parent, self.app / "versions")
        for relative in ("venv/bin/python", "src/vpsmith/__main__.py", "deploy/vpsmith", "constraints.txt"):
            self.assertTrue((version / relative).exists(), relative)
        self.assertEqual(
            (version / "VERSION").read_text(), f"{VERSION} (ansible-core 2.20.10, community.general 13.5.0)\n"
        )
        # Built at its final path with the exact pins: venvs and editable installs keep absolute paths.
        self.assertIn(
            f"pip install -q --disable-pip-version-check -c {version}/constraints.txt", self.calls.read_text()
        )
        launcher = self.launcher.read_text()
        for line in ("pinned=1", 'source "$app/current/deploy/vpsmith" "$@"'):
            self.assertIn(line, launcher)
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"installed: {VERSION} (ansible-core", self.installed("status").stdout)

    def test_a_release_install_needs_a_clean_checkout_of_its_tag(self):
        (self.state / "dirty").write_text(" M src/vpsmith/studio/__init__.py\n")
        self.assert_refused(self.run_script("install"), "uncommitted changes")
        (self.state / "dirty").unlink()
        (self.state / "tag").write_text("v0.0.1\n")
        self.assert_refused(self.run_script("install"), f"is not tagged v{VERSION}")
        self.assertFalse(self.launcher.exists())
        version = self.install("--dev")
        self.assertTrue((version / "VERSION").read_text().startswith(f"{VERSION}+dev.1234abc-dirty "))

    def test_reinstall_is_a_no_op_and_the_checkout_copy_defers_to_the_launcher(self):
        self.install()
        again = self.run_script("install")
        self.assertIn("already installed", again.stdout)
        self.assertIn(f"installed: {VERSION}", self.run_script("status").stdout)

    def test_install_takes_the_collection_from_github_when_galaxy_is_down(self):
        (self.state / "galaxy-down").write_text("requirements.yml")
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ansible Galaxy did not deliver community.general 13.5.0", result.stdout)
        self.assertIn("git+https://github.com/ansible-collections/community.general.git,13.5.0", self.calls.read_text())

    def test_install_names_the_missing_collection_when_both_sources_are_down(self):
        (self.state / "galaxy-down").write_text("collection install")
        result = self.run_script("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not available from Ansible Galaxy or GitHub", result.stderr)
        self.assertEqual(list((self.app / "versions").iterdir()), [])  # the half version is gone
        (self.state / "galaxy-down").unlink()
        first = self.install()
        (self.state / "galaxy-down").write_text("collection install")
        self.assert_cancelled(self.run_script("update"), "is not available", first)
        self.assertEqual(list((self.app / "versions").iterdir()), [first])

    def test_install_refuses_foreign_files(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("#!/bin/sh\necho someone else\n")
        result = self.run_script("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not created by VPSmith", result.stderr)
        self.assertEqual(self.launcher.read_text(), "#!/bin/sh\necho someone else\n")

    def test_start_stop_reports_link_and_survives_terminal(self):
        self.install()
        started = self.installed_ok("start")
        self.assertIn(f"http://vpsmith.localhost:{self.port}/?access=n", started.stdout)
        self.assertIn("running:   yes", self.installed("status").stdout)
        self.assertEqual(self.installed("start").returncode, 0)  # already running: no-op
        self.installed_ok("stop")
        self.assertIn("running:   no", self.installed("status").stdout)

    def test_start_refuses_a_port_another_server_holds(self):
        self.install()
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("127.0.0.1", self.port))
            other.listen(1)
            replier = subprocess.Popen(
                [
                    "/usr/bin/python3",
                    "-c",
                    "import socket,sys\ns=socket.socket(fileno=int(sys.argv[1]))\nwhile 1:\n c,_=s.accept()\n for l in c.makefile('rb'):\n  if l==b'\\r\\n':break\n c.sendall(b'HTTP/1.0 200 OK\\r\\n\\r\\n');c.close()",
                    str(other.fileno()),
                ],
                pass_fds=(other.fileno(),),
                env={"PATH": "/usr/bin:/bin"},
            )
            try:
                result = self.installed("start")
            finally:
                replier.kill()
                replier.wait()
        self.assert_refused(result, "already in use")

    def test_start_reinstalls_lost_system_packages_and_names_a_broken_runtime(self):
        version = self.install()
        # A station that is itself a container lost its system packages when it was recreated.
        (self.state / "missing").write_text("age\ngh\n")
        self.installed_ok("start")
        self.assertIn("sudo apt-get install -y --no-install-recommends age gh", self.calls.read_text())
        self.assertEqual(self.installed("stop").returncode, 0)
        (self.state / "missing").unlink()
        (version / "venv/bin/python").unlink()  # for example after a Python change in the image
        self.assert_refused(self.installed("start"), "does not run", "deploy/vpsmith update")

    def test_stop_fails_and_keeps_unsealed_workspace(self):
        self.install()
        (self.data / "open" / "alpha").mkdir(parents=True)
        result = self.installed("stop")
        self.assertEqual(result.returncode, 1)
        self.assertIn("NOT SEALED: alpha", result.stdout)
        self.assertTrue((self.data / "open" / "alpha").is_dir())

    def test_update_installs_beside_keeps_a_copy_switches_and_restarts(self):
        first = self.install()
        self.write_project("alpha", "sealed by the first version\n")
        self.assertEqual(self.installed("start").returncode, 0)
        result = self.update()
        second = self.current()
        self.assertNotEqual(second, first)
        self.assertEqual((self.app / "previous").resolve(), first)
        self.assertEqual((self.data / "pre-update/version").read_text(), f"{first.name}\n")
        copy = self.data / "pre-update/projects/alpha.vpsmith.age"
        self.assertEqual(copy.read_text(), "sealed by the first version\n")
        self.assertIn(f"http://vpsmith.localhost:{self.port}/?access=n", result.stdout)  # running again
        for line in ("running:   yes", "rollback:  to"):
            self.assertIn(line, self.installed("status").stdout)
        self.update()  # keeps only the active and the previous version
        self.assertEqual({path.name for path in (self.app / "versions").iterdir()}, {second.name, self.current().name})

    def test_update_keeps_the_settings_pinned_at_install(self):
        self.install()
        launcher = self.launcher.read_text()
        elsewhere = {"VPSMITH_PORT": "1", "XDG_DATA_HOME": str(self.home / "elsewhere")}
        self.update(env=elsewhere)
        self.assertEqual(self.launcher.read_text(), launcher)
        self.assertEqual(self.current().parent, self.app / "versions")
        self.assertFalse((self.home / "elsewhere").exists())

    def test_update_is_cancelled_while_a_workspace_is_unsealed(self):
        first = self.install()
        (self.data / "open" / "alpha").mkdir(parents=True)
        self.assert_cancelled(self.run_script("update"), "update cancelled before switching", first)
        self.assertEqual(list((self.app / "versions").iterdir()), [first])
        self.assertFalse((self.data / "pre-update").exists())

    def test_update_runs_only_from_a_checkout(self):
        self.install()
        self.assert_refused(self.installed("update"), "runs from a checkout")

    def test_rollback_restores_the_previous_version_and_its_projects(self):
        first = self.install()
        self.write_project("alpha", "before the update\n")
        self.update()
        self.write_project("alpha", "migrated by the new version\n")
        self.write_project("beta", "created after the update\n")
        self.assert_refused(self.installed("rollback"), "--discard-changes-since-update")
        self.assertNotEqual(self.current(), first)
        result = self.installed("rollback", "--discard-changes-since-update")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.current(), first)
        self.assertFalse((self.app / "previous").exists())
        projects = self.data / "projects"
        self.assertEqual((projects / "alpha.vpsmith.age").read_text(), "before the update\n")
        self.assertFalse((projects / "beta.vpsmith.age").exists())
        discarded = self.data / "pre-update/discarded"
        self.assertEqual((discarded / "alpha.vpsmith.age").read_text(), "migrated by the new version\n")
        self.assertTrue((discarded / "beta.vpsmith.age").exists())
        self.assertIn("no rollback available", self.installed("rollback", "--discard-changes-since-update").stderr)

    def test_rollback_is_cancelled_while_a_workspace_is_unsealed(self):
        self.install()
        self.update()
        updated = self.current()
        (self.data / "open" / "alpha").mkdir(parents=True)
        result = self.installed("rollback", "--discard-changes-since-update")
        self.assert_cancelled(result, "rollback cancelled", updated)

    def test_update_replaces_an_unversioned_install_once(self):
        # The layout before 1.0.0: one flat app directory and a launcher that is a full copy of the script.
        for relative in ("venv/bin", "src/vpsmith"):
            (self.app / relative).mkdir(parents=True)
        (self.app / "MANAGED").write_text("# Managed by VPSmith (deploy/vpsmith)\n")
        (self.app / "VERSION").write_text("d30e3b4-dirty\n")
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text(
            '#!/usr/bin/env bash\n# Managed by VPSmith (deploy/vpsmith)\ndeclare -- mode="native"\n'
            '[ "$1" != stop ] || echo "legacy stop" >> "$STUB_LOG"\n'
        )
        self.launcher.chmod(0o755)
        self.write_project("alpha", "sealed by the unversioned install\n")
        self.update()
        self.assertIn("legacy stop", self.calls.read_text())
        self.assertEqual({path.name for path in self.app.iterdir()}, {"MANAGED", "versions", "current"})
        self.assertIn("pinned=1", self.launcher.read_text())
        self.assertEqual((self.data / "pre-update/version").read_text(), "legacy\n")
        self.assertIn("no rollback available", self.installed("rollback", "--discard-changes-since-update").stderr)

    def test_update_refuses_the_removed_container_runtime(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text(
            '#!/usr/bin/env bash\n# Managed by VPSmith (deploy/vpsmith)\ndeclare -- mode="container"\n'
        )
        self.assert_refused(self.run_script("update"), "container runtime is no longer supported")

    def test_uninstall_keeps_data_and_removes_only_owned_resources(self):
        self.install()
        self.write_project("alpha", "sealed\n")
        self.installed_ok("uninstall")
        for path in (self.launcher, self.app, self.home / ".local/state/vpsmith"):
            self.assertFalse(path.exists(), path)
        self.assertEqual((self.data / "projects" / "alpha.vpsmith.age").read_text(), "sealed\n")
        self.assertNotIn("apt-get", self.calls.read_text())
        self.assertIn("not installed", self.run_script("uninstall").stdout)  # repeatable

    def test_purge_requires_explicit_consent_and_deletes_all_data(self):
        self.install()
        self.update()
        (self.data / "backups" / "a").mkdir(parents=True)
        self.assert_refused(self.installed("purge"))
        self.assertTrue(self.data.exists() and self.launcher.exists())
        result = self.installed_ok("purge", "--delete-all-data")
        for path in (self.data, self.app, self.launcher, self.home / ".local/state/vpsmith"):
            self.assertFalse(path.exists(), path)
        self.assertIn("no secure physical erasure", result.stdout)

    def test_browser_link_is_a_single_use_ticket_never_the_access_key(self):
        self.install()
        started = self.installed_ok("start", env={"DISPLAY": ":0"})
        self.assertIn(f"http://vpsmith.localhost:{self.port}/?access=n", started.stdout)  # the terminal shows the key
        deadline = time.monotonic() + 10
        while "xdg-open" not in self.calls.read_text() and time.monotonic() < deadline:
            time.sleep(0.05)
        ticket = self.home.parent / "run" / "vpsmith" / "ticket"
        value = ticket.read_text().strip()
        opened = [line for line in self.calls.read_text().splitlines() if line.startswith("xdg-open ")]
        self.assertEqual(opened, [f"xdg-open http://vpsmith.localhost:{self.port}/?access={value}"])
        # Command lines are readable by every local user: never the stub's key "n". A prefix check failed
        # whenever the random ticket happened to start with "n".
        self.assertNotEqual(value, "n")
        self.assertEqual(ticket.stat().st_mode & 0o777, 0o600)

    def test_a_reused_pid_is_never_taken_for_studio(self):
        self.install()
        runtime = self.home.parent / "run" / "vpsmith"
        runtime.mkdir(parents=True, exist_ok=True)
        foreign = subprocess.Popen(["sleep", "30"])
        self.addCleanup(foreign.wait)
        self.addCleanup(foreign.kill)
        (runtime / "pid").write_text(f"{foreign.pid}\n")  # left by a Studio that crashed a minute ago
        os.utime(runtime / "pid", (time.time() - 60,) * 2)
        self.assertIn("running:   no", self.installed("status").stdout)
        self.assertEqual(self.installed("stop").returncode, 0)
        self.assertIsNone(foreign.poll(), "stop signalled a process that is not Studio")

    def test_a_running_studio_is_found_without_its_pid_file_and_after_a_standby(self):
        first = self.install()
        runtime = self.home.parent / "run" / "vpsmith"
        # A standby that stops the clock of the processes makes the PID file older than its process. The end of a
        # login session removes the runtime directory. A different session can have no runtime directory at all.
        cases = {
            "standby": lambda: (os.utime(runtime / "pid", (time.time() - 3600,) * 2), {})[1],
            "runtime directory removed": lambda: (shutil.rmtree(runtime), {})[1],
            "other session": lambda: {"XDG_RUNTIME_DIR": ""},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.installed_ok("start")
                env = change()
                self.assertIn("running:   yes", self.installed("status", env=env).stdout)
                if name != "standby":  # the link is gone: say so instead of naming the port as taken
                    self.assert_refused(self.installed("start", env=env), "vpsmith restart")
                self.assertIn("Stopping Studio", self.installed_ok("stop", env=env).stdout)
                self.assertIn("running:   no", self.installed("status").stdout)
        self.installed_ok("start")
        shutil.rmtree(runtime)
        self.assertIn("Stopping Studio", self.update().stdout)
        self.assertNotEqual(self.current(), first)
        self.assertIn("running:   yes", self.installed("status").stdout)

    def test_a_foreign_process_with_the_lock_file_open_is_never_stopped(self):
        self.install()
        foreign = subprocess.Popen(["sleep", "30"], stdin=(self.data / "studio.lock").open("w"))
        self.addCleanup(foreign.wait)
        self.addCleanup(foreign.kill)
        self.assertIn("running:   no", self.installed("status").stdout)
        self.installed_ok("stop")
        self.assertIsNone(foreign.poll(), "stop signalled a process that is not Studio")

    def test_without_a_user_runtime_directory_the_link_stays_in_private_state(self):
        self.install()
        env = {"XDG_RUNTIME_DIR": ""}
        self.installed_ok("start", env=env)
        runtime = self.home / ".local/state/vpsmith/run"
        self.assertTrue((runtime / "access").is_file())
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.installed("stop", env=env).returncode, 0)


if __name__ == "__main__":
    unittest.main()
