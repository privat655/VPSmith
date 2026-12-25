import os
import pwd
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from vpsmith.platform import workflows
from vpsmith.platform.ansible import AnsibleTarget, PlaybookContext, run_playbook
from vpsmith.platform.bootstrap import ensure_ssh_keypair
from vpsmith.platform.model import State, TargetState
from vpsmith.platform.state import save_state
from vpsmith.platform.workspace import Workspace


@dataclass(frozen=True)
class SSHD:
    """A test sshd: its executable, the command prefix for root, its folder, its port and the login that it accepts."""

    executable: str
    privilege: list[str]
    root: Path
    authorized_keys: Path
    user: str
    port: int


class SSHHostKeyIntegrationTests(unittest.TestCase):
    def tools(self):
        """The tools a test sshd needs, and the command prefix that runs it as root."""
        self.enterContext(mock.patch.dict(os.environ, {"ANSIBLE_HOST_KEY_CHECKING": "False"}))
        tools = {name: shutil.which(name) for name in ("ansible-playbook", "ssh-keygen", "sshd")}
        missing = sorted(name for name, path in tools.items() if path is None)
        if missing:
            self.fail(f"integration test requires: {', '.join(missing)}")
        privilege = []
        if os.geteuid() != 0:
            sudo = shutil.which("sudo")
            if sudo is None:
                self.fail("integration test requires root or passwordless sudo")
            probe = subprocess.run([sudo, "-n", "true"], capture_output=True, text=True, check=False)
            if probe.returncode != 0:
                self.fail("integration test requires root or passwordless sudo")
            privilege = [sudo, "-n"]
        return tools, privilege

    def test_first_contact_records_host_key_and_changed_key_is_rejected(self):
        tools, privilege = self.tools()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data with spaces"
            data_dir.mkdir()
            ensure_ssh_keypair(data_dir)
            authorized_keys = root / "authorized_keys"
            authorized_keys.write_text(
                (data_dir / "ssh" / "id_ed25519.pub").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            os.chmod(authorized_keys, 0o600)
            host_a = root / "host_a"
            host_b = root / "host_b"
            self._keygen(tools["ssh-keygen"], host_a)
            self._keygen(tools["ssh-keygen"], host_b)
            port = self._free_port()
            user = pwd.getpwuid(os.getuid()).pw_name
            target = AnsibleTarget(host="127.0.0.1", user=user, port=port)
            playbook = root / "probe.yml"
            playbook.write_text(
                "---\n"
                "- name: Probe SSH\n"
                "  hosts: all\n"
                "  gather_facts: false\n"
                "  tasks:\n"
                "    - name: Ping\n"
                "      ansible.builtin.ping:\n"
                "    - name: Run a module through sudo over the pipelined connection, as packages do\n"
                "      become: true\n"
                "      ansible.builtin.command: id -u\n"
                "      register: privileged\n"
                "      changed_when: false\n"
                "      failed_when: privileged.stdout != '0'\n",
                encoding="utf-8",
            )

            self._prepare_sshd_runtime(privilege)
            sshd = SSHD(tools["sshd"], privilege, root, authorized_keys, user, port)
            server = self._start_sshd(sshd, host_a, "a")
            try:
                first = run_playbook(PlaybookContext(data_dir, target), playbook)
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            finally:
                self._stop_sshd(privilege, server)

            known_hosts = data_dir / "ssh" / "known_hosts"
            self.assertTrue(known_hosts.is_file())
            first_known_hosts = known_hosts.read_text(encoding="utf-8")
            self.assertTrue(first_known_hosts.strip())

            server = self._start_sshd(sshd, host_b, "b")
            try:
                changed = run_playbook(PlaybookContext(data_dir, target), playbook)
            finally:
                self._stop_sshd(privilege, server)

            self.assertNotEqual(changed.returncode, 0)
            output = changed.stdout + changed.stderr
            self.assertTrue(
                "REMOTE HOST IDENTIFICATION HAS CHANGED" in output or "Host key verification failed" in output,
                output,
            )
            self.assertEqual(known_hosts.read_text(encoding="utf-8"), first_known_hosts)

    def test_a_rotated_ssh_key_replaces_the_old_one_at_a_real_sshd(self):
        """workflows.rotate_ssh_key against OpenSSH; its playbook copy edits a temporary file, never ~/.ssh."""
        tools, privilege = self.tools()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            ensure_ssh_keypair(project)
            old_private = root / "old_key"
            shutil.copy(project / "ssh" / "id_ed25519", old_private)
            authorized_keys = root / "authorized_keys"
            # The old key with options and a comment of its own: revoking matches the key itself.
            old_key = (project / "ssh" / "id_ed25519.pub").read_text(encoding="utf-8").split()[:2]
            authorized_keys.write_text(f'from="127.0.0.1" {" ".join(old_key)} added by hand\n', encoding="utf-8")
            os.chmod(authorized_keys, 0o600)
            host_key = root / "host"
            self._keygen(tools["ssh-keygen"], host_key)
            port, user = self._free_port(), pwd.getpwuid(os.getuid()).pw_name
            save_state(project, State("rotate", target=TargetState("127.0.0.1", user, port, bootstrap_complete=True)))
            automation = root / "automation"
            shutil.copytree(workflows.AUTOMATION, automation)
            playbook = automation / "authorized-key.yml"
            playbook.write_text(playbook.read_text().replace("~/.ssh/authorized_keys", str(authorized_keys)))
            self._prepare_sshd_runtime(privilege)
            server = self._start_sshd(SSHD(tools["sshd"], privilege, root, authorized_keys, user, port), host_key, "r")
            try:
                workspace, lines, seals = Workspace(project, root / "backups"), [], []
                with mock.patch.object(workflows, "AUTOMATION", automation):
                    outcome = workflows.rotate_ssh_key(workspace, lines.append, seal=lambda: seals.append(True))
                self.assertEqual(outcome.status, "success", "".join(lines))
                self.assertEqual(seals, [True])
                new_key = (project / "ssh" / "id_ed25519.pub").read_text(encoding="utf-8").strip()
                self.assertEqual(authorized_keys.read_text(encoding="utf-8").splitlines(), [new_key])
                ping = automation / "test-connection.yml"
                self.assertEqual(run_playbook(PlaybookContext(project, workspace.target), ping).returncode, 0)
                refused = run_playbook(PlaybookContext(project, workspace.target, private_key=old_private), ping)
                self.assertNotEqual(refused.returncode, 0)  # the old key no longer gets in
            finally:
                self._stop_sshd(privilege, server)

    @staticmethod
    def _keygen(executable, path):
        result = subprocess.run(
            [executable, "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)

    @staticmethod
    def _free_port():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    @staticmethod
    def _prepare_sshd_runtime(privilege):
        result = subprocess.run(
            [*privilege, "mkdir", "-p", "/run/sshd"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)

    def _start_sshd(self, sshd, host_key, suffix):
        pid_file = sshd.root / f"sshd-{suffix}.pid"
        log_file = sshd.root / f"sshd-{suffix}.log"
        config = sshd.root / f"sshd-{suffix}.conf"
        config.write_text(
            "\n".join(
                (
                    f"Port {sshd.port}",
                    "ListenAddress 127.0.0.1",
                    f"HostKey {host_key}",
                    f"PidFile {pid_file}",
                    f"AuthorizedKeysFile {sshd.authorized_keys}",
                    "PubkeyAuthentication yes",
                    "PasswordAuthentication no",
                    "KbdInteractiveAuthentication no",
                    "PermitRootLogin no",
                    "UsePAM yes",
                    "StrictModes no",
                    "UseDNS no",
                    f"AllowUsers {sshd.user}",
                    "Subsystem sftp internal-sftp",
                    "LogLevel ERROR",
                    "",
                )
            ),
            encoding="utf-8",
        )
        check = subprocess.run(
            [*sshd.privilege, sshd.executable, "-t", "-f", str(config)],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        start = subprocess.run(
            [*sshd.privilege, sshd.executable, "-f", str(config), "-E", str(log_file)],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(start.returncode, 0, start.stderr)
        self._wait_for_port(sshd.port, log_file)
        return pid_file

    def _stop_sshd(self, privilege, pid_file):
        if not pid_file.exists():
            return
        pid = pid_file.read_text(encoding="ascii").strip()
        subprocess.run([*privilege, "kill", "-TERM", pid], capture_output=True, text=True, check=False)
        deadline = time.monotonic() + 5
        while pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    def _wait_for_port(self, port, log_file):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.05)
        log = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
        self.fail(f"test sshd did not start: {log}")


if __name__ == "__main__":
    unittest.main()
