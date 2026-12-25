import hashlib
import json
import os
import pwd
import resource
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_ssh_hostkey
import yaml

from vpsmith.platform.ansible import AnsibleTarget, connection_vars, playbook_argv
from vpsmith.platform.bootstrap import ensure_ssh_keypair

AUTOMATION = Path(__file__).resolve().parents[2] / "automation"
# The address space of the controller and of the remote Python in the large archive test, less than the archive.
LIMIT = 512 * 1024 * 1024


def with_temp_directory(name: str, directory: Path, root: Path) -> Path:
    """The automation playbook with its archive directory (TMPDIR, /var/tmp in production) moved to ``directory``."""
    play = yaml.safe_load((AUTOMATION / name).read_text())
    play[0]["environment"] = {"TMPDIR": str(directory)}
    playbook = root / name
    playbook.write_text(yaml.safe_dump(play))
    return playbook


def run_with_memory_limit(argv):
    """The result of the command. The command and each process that it starts get `LIMIT` bytes of address space."""
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=90,
        env={**os.environ, "ANSIBLE_SSH_ARGS": "-o ControlMaster=no"},
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT)),
    )


def shared_directory(root):
    """The folder `root / "shared"`, which all users can write, as `/var/tmp`."""
    shared = root / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    return shared


def install_tar(root, script):
    """Put an executable `tar` with the Python code `script` into `root / "bin"`."""
    binary = root / "bin"
    binary.mkdir()
    (binary / "tar").write_text(script)
    (binary / "tar").chmod(0o700)


def run_local_playbook(root, name, values, umask):
    """The result of the automation playbook on the local host.

    `TMPDIR` is `root / "shared"`, and the `tar` of `root / "bin"` comes first on the `PATH`.
    """
    shared = root / "shared"
    env = {
        **os.environ,
        "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
        "TMPDIR": str(shared),
        "ANSIBLE_HOME": str(root / "ansible-home"),
        "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
        "ANSIBLE_REMOTE_TEMP": str(root / "ansible-remote"),
    }
    return subprocess.run(
        [
            "ansible-playbook",
            "-i",
            "managed,",
            "-c",
            "local",
            "-e",
            json.dumps(values),
            str(with_temp_directory(name, shared, root)),
        ],
        cwd=root,
        env=env,
        umask=umask,
        capture_output=True,
        text=True,
        timeout=45,
    )


class BackupAutomationTests(unittest.TestCase):
    def assert_tools(self, *tools):
        """Each tool is on the `PATH`."""
        for tool in tools:
            self.assertIsNotNone(shutil.which(tool), f"integration test requires {tool}")

    def assert_private_archive(self, output):
        """The verbose output shows a folder with mode 0700 and an archive with mode 0600 of the login user."""
        records = [
            json.loads(line.split(" => ", 1)[1])
            for line in output.splitlines()
            if line.startswith(("changed: [managed] => {", "ok: [managed] => {")) and line.endswith("}")
        ]
        directory = next(row for row in records if row.get("state") == "directory" and "path" in row)
        archive = next(row for row in records if row.get("path", "").endswith("/archive.tar.zst"))
        self.assertEqual((directory["mode"], directory["uid"]), ("0700", os.getuid()))
        self.assertEqual((archive["mode"], archive["uid"]), ("0600", os.getuid()))

    def assert_download(self, destination, source, digest):
        """The download is larger than `LIMIT`, and it holds the source with the same SHA-256 digest."""
        self.assertGreater(destination.stat().st_size, LIMIT)
        with subprocess.Popen(
            ["tar", "--zstd", "-xOf", str(destination), str(source).lstrip("/")],
            stdout=subprocess.PIPE,
        ) as extracted:
            self.assertEqual(hashlib.file_digest(extracted.stdout, "sha256").hexdigest(), digest.hexdigest())
            self.assertEqual(extracted.wait(), 0)

    def write_root_only_data(self, source):
        """Write 544 MiB of random data to `source` that only root can read. Return the SHA-256 hash of the data."""
        digest = hashlib.sha256()
        with source.open("wb") as output:
            for _ in range(544):
                chunk = os.urandom(1024 * 1024)
                output.write(chunk)
                digest.update(chunk)
        source.chmod(0o600)
        subprocess.run(["sudo", "-n", "chown", "root:root", str(source)], check=True)
        with self.assertRaises(PermissionError):
            source.open("rb")
        return digest

    def test_large_archives_over_nonroot_ssh_with_become_use_bounded_memory(self):
        self.assertNotEqual(os.geteuid(), 0, "this test requires a non-root SSH login with passwordless sudo")
        self.assert_tools("ansible-playbook", "tar", "zstd", "sshd", "sudo", "prlimit")
        subprocess.run(["sudo", "-n", "true"], check=True)
        ssh = test_ssh_hostkey.SSHHostKeyIntegrationTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            data.mkdir()
            ensure_ssh_keypair(data)
            host_key = root / "host"
            ssh._keygen(shutil.which("ssh-keygen"), host_key)
            port = ssh._free_port()
            user = pwd.getpwuid(os.getuid()).pw_name
            ssh._prepare_sshd_runtime(["sudo", "-n"])
            sshd = test_ssh_hostkey.SSHD(
                shutil.which("sshd"), ["sudo", "-n"], root, data / "ssh/id_ed25519.pub", user, port
            )
            server = ssh._start_sshd(sshd, host_key, "archive")
            try:
                shared = root / "staging"
                shared.mkdir(mode=0o700)
                source = root / "root-only-data"
                digest = self.write_root_only_data(source)
                interpreter = root / "limited-python"
                interpreter.write_text(f'#!/bin/sh\nexec /usr/bin/prlimit --as={LIMIT} /usr/bin/python3 "$@"\n')
                interpreter.chmod(0o700)
                for name in ("backup.yml", "fetch_artifacts.yml"):
                    for fail_fetch in (False, True):
                        with self.subTest(playbook=name, fail_fetch=fail_fetch):
                            playbook = with_temp_directory(name, shared, root)
                            destination = root / "download.tar.zst"
                            if fail_fetch:
                                destination = source / "not-a-directory"
                            values = dict(
                                vpsmith_persistent_paths=[str(source)],
                                vpsmith_artifact_paths=[str(source)],
                                vpsmith_archive_local=str(destination),
                                ansible_python_interpreter=str(interpreter),
                            )
                            target = AnsibleTarget("127.0.0.1", user, port)
                            argv = playbook_argv(playbook, target, data)
                            values.update(connection_vars(target, data))
                            argv[1:1] = ["-v", "-e", json.dumps(values)]
                            result = run_with_memory_limit(argv)
                            self.assertEqual(result.returncode == 0, not fail_fetch, result.stdout + result.stderr)
                            if fail_fetch:  # sftp only: the transfer error itself, not a bare "Task failed."
                                self.assertIn("failed to transfer file", result.stdout + result.stderr)
                            self.assert_private_archive(result.stdout)
                            self.assertEqual(list(shared.iterdir()), [])
                            if not fail_fetch:
                                self.assert_download(destination, source, digest)
                                destination.unlink()
            finally:
                ssh._stop_sshd(["sudo", "-n"], server)

    def test_archives_are_private_before_writing_and_cleaned_after_fetch(self):
        self.assert_tools("ansible-playbook", "tar", "zstd")
        for playbook in ("backup.yml", "fetch_artifacts.yml"):
            for umask, fail_fetch in ((0o000, False), (0o022, False), (0o022, True)):
                with self.subTest(playbook=playbook, umask=umask, fail_fetch=fail_fetch):
                    self.check_archive(playbook, umask, fail_fetch)

    def check_archive(self, playbook, umask, fail_fetch):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = shared_directory(root)
            source = root / "source.txt"
            source.write_text("private synthetic marker\n")
            source.chmod(0o600)
            observations = root / "archive-observations.jsonl"
            install_tar(
                root,
                f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
if "-cf" in args:
    archive = Path(args[args.index("-cf") + 1])
    shared = Path({str(shared)!r})
    assert archive.is_relative_to(shared), archive
    parents = []
    parent = archive.parent
    while parent != shared:
        parents.append(parent.stat().st_mode & 0o777)
        parent = parent.parent
    private = any(mode & 0o077 == 0 for mode in parents)
    if archive.exists():
        private |= archive.stat().st_mode & 0o077 == 0
    with open({str(observations)!r}, "a") as record:
        record.write(json.dumps({{"private_before_write": private, "archive": str(archive)}}) + "\\n")
raise SystemExit(subprocess.call([{shutil.which("tar")!r}, *args]))
""",
            )
            destination = root / "download.tar.zst"
            if fail_fetch:
                blocked = root / "blocked"
                blocked.write_text("not a directory\n")
                destination = blocked / "download.tar.zst"
            values = dict(
                vpsmith_persistent_paths=[str(source)],
                vpsmith_artifact_paths=[str(source)],
                vpsmith_archive_local=str(destination),
                ansible_become=False,
                ansible_python_interpreter=sys.executable,
            )
            result = run_local_playbook(root, playbook, values, umask)
            self.assertEqual(result.returncode == 0, not fail_fetch, result.stdout + result.stderr)
            records = [json.loads(line) for line in observations.read_text().splitlines()]
            self.assertEqual(len(records), 1)
            self.assertTrue(records[0]["private_before_write"], records[0])
            self.assertEqual(list(shared.iterdir()), [])
            if not fail_fetch:
                extracted = subprocess.run(
                    [shutil.which("tar"), "--zstd", "-xOf", str(destination), str(source).lstrip("/")],
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(extracted.stdout, b"private synthetic marker\n")

    def test_restore_uploads_into_private_directory_and_cleans_it(self):
        self.assert_tools("ansible-playbook", "tar", "zstd")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = shared_directory(root)
            target, undeclared = root / "data" / "restored", root / "data" / "undeclared"
            for folder in (target, undeclared):
                folder.mkdir(parents=True)
                (folder / "value.txt").write_text("restored marker\n")
            archive = root / "storage.tar.zst"
            members = [str(folder).lstrip("/") for folder in (target, undeclared)]
            subprocess.run(["tar", "--zstd", "-C", "/", "-cf", str(archive), *members], check=True)
            for folder in (target, undeclared):
                shutil.rmtree(folder)
            observations = root / "observations.json"
            install_tar(
                root,
                f"""#!{sys.executable}
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
archive = Path(args[args.index("-xf") + 1])
Path({str(observations)!r}).write_text(json.dumps({{"dir": archive.parent.stat().st_mode & 0o777,
    "file": archive.stat().st_mode & 0o777, "in_shared": archive.is_relative_to({str(shared)!r})}}))
raise SystemExit(subprocess.call([{shutil.which("tar")!r}, *args]))
""",
            )
            values = dict(
                vpsmith_persistent_paths=[str(target)],
                vpsmith_archive_paths=[str(target)],
                vpsmith_archive_local=str(archive),
                ansible_become=False,
                ansible_python_interpreter=sys.executable,
            )
            result = run_local_playbook(root, "restore.yml", values, 0o022)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            seen = json.loads(observations.read_text())
            self.assertEqual((seen["dir"], seen["file"], seen["in_shared"]), (0o700, 0o600, True))
            self.assertEqual(list(shared.iterdir()), [])
            self.assertEqual((target / "value.txt").read_text(), "restored marker\n")
            # tar extracts the declared paths only, also if the archive holds more.
            self.assertFalse(undeclared.exists())
            # A safety point of a release without paths holds nothing: tar does not start.
            observations.unlink()
            shutil.rmtree(target)
            result = run_local_playbook(root, "restore.yml", {**values, "vpsmith_archive_paths": []}, 0o022)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(observations.exists() or target.exists())
