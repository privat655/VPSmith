import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from vpsmith.platform.ansible import (
    AnsibleError,
    AnsibleTarget,
    PlaybookContext,
    connection_vars,
    known_host_fingerprint,
    playbook_argv,
    run_playbook,
)
from vpsmith.platform.bootstrap import (
    BootstrapError,
    ensure_ssh_keypair,
    generate_ssh_keypair,
    public_key_fingerprint,
    render_cloud_init,
)


class BootstrapTests(unittest.TestCase):
    def test_known_host_fingerprint_uses_ssh_keygen_fingerprint_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            known_hosts = Path(tmp) / "ssh" / "known_hosts"
            known_hosts.parent.mkdir()
            known_hosts.write_text("host key\n", encoding="utf-8")
            execute = lambda argv: subprocess.CompletedProcess(
                argv, 0, "# Host example.test found: line 1\nexample.test ED25519 SHA256:abc\n", ""
            )
            self.assertEqual(
                known_host_fingerprint(Path(tmp), AnsibleTarget("example.test", "vpsmith"), execute=execute),
                "SHA256:abc",
            )

    def test_keypair_is_generated_with_ssh_keygen_ed25519_and_private_mode_0600(self):
        calls = []

        def execute(argv, **kwargs):
            calls.append(tuple(argv))
            private_key = Path(argv[argv.index("-f") + 1])
            private_key.write_text("private-test-key\n", encoding="utf-8")
            private_key.with_suffix(".pub").write_text("ssh-ed25519 dGVzdA==\n", encoding="utf-8")
            os.chmod(private_key, 0o644)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            private_key, public_key = ensure_ssh_keypair(Path(tmp), execute=execute)
            ensure_ssh_keypair(Path(tmp), execute=execute)

            self.assertEqual(len(calls), 1)
            argv = calls[0]
            self.assertEqual(argv[0], "ssh-keygen")
            self.assertEqual(argv[argv.index("-t") + 1], "ed25519")
            self.assertEqual(argv[argv.index("-N") + 1], "")
            self.assertEqual(Path(argv[argv.index("-f") + 1]), private_key)
            self.assertEqual(public_key, private_key.with_suffix(".pub"))
            self.assertEqual(private_key.stat().st_mode & 0o777, 0o600)

    def test_a_new_keypair_and_its_fingerprint_match_openssh(self):
        with tempfile.TemporaryDirectory() as tmp:
            private_key, public_key = generate_ssh_keypair(Path(tmp) / "new")
            self.assertEqual(private_key.stat().st_mode & 0o777, 0o600)
            listed = subprocess.run(
                ["ssh-keygen", "-l", "-f", str(public_key)], capture_output=True, text=True, check=True
            )
            self.assertEqual(public_key_fingerprint(public_key.read_text()), listed.stdout.split()[1])
            # The key goes to the server: its comment does not name the user or this computer.
            self.assertEqual(public_key.read_text().split()[2:], ["vpsmith"])

    def test_incomplete_or_failed_key_generation_is_not_silently_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            ssh_dir = data_dir / "ssh"
            ssh_dir.mkdir()
            (ssh_dir / "id_ed25519").write_text("existing\n", encoding="utf-8")
            with self.assertRaisesRegex(BootstrapError, "incomplete"):
                ensure_ssh_keypair(data_dir, execute=lambda argv: self.fail("must not execute"))

        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.CompletedProcess(["ssh-keygen"], 7, "", "generation failed")
            with self.assertRaisesRegex(BootstrapError, "exit code 7"):
                ensure_ssh_keypair(Path(tmp), execute=lambda argv: result)

    def test_cloud_init_is_rendered_only_from_selected_core_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "core-test"
            root.mkdir()
            (root / "cloud-init.yaml.j2").write_text(
                "#cloud-config\nkey: {{ ssh_public_key }}\nname: {{ name }}\n",
                encoding="utf-8",
            )
            package = SimpleNamespace(kind="core", path=root)

            rendered = render_cloud_init(
                package,
                ssh_public_key="ssh-ed25519 dGVzdA==",
                values={"name": "demo"},
            )

            self.assertEqual(
                rendered,
                "#cloud-config\nkey: ssh-ed25519 dGVzdA==\nname: demo\n",
            )

    def test_cloud_init_rejects_apps_invalid_keys_and_16kib_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            template = root / "cloud-init.yaml.j2"
            template.write_text("ok\n", encoding="utf-8")
            with self.assertRaisesRegex(BootstrapError, "core package"):
                render_cloud_init(
                    SimpleNamespace(kind="app", path=root),
                    ssh_public_key="ssh-ed25519 dGVzdA==",
                )
            with self.assertRaisesRegex(BootstrapError, "Ed25519"):
                render_cloud_init(
                    SimpleNamespace(kind="core", path=root),
                    ssh_public_key="not-a-public-key",
                )
            template.write_text("x" * 16384, encoding="utf-8")
            with self.assertRaisesRegex(BootstrapError, "16384"):
                render_cloud_init(
                    SimpleNamespace(kind="core", path=root),
                    ssh_public_key="ssh-ed25519 dGVzdA==",
                )

    def test_ansible_uses_openssh_accept_new_and_dedicated_known_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            target = AnsibleTarget(host="127.0.0.1", user="vpsmith", port=2222)
            playbook = Path("automation/bootstrap.yml")

            argv = playbook_argv(playbook, target, data_dir)

            self.assertEqual(argv[0], "ansible-playbook")
            self.assertIn("--force-handlers", argv)
            self.assertEqual(argv[argv.index("-c") + 1], "ssh")
            self.assertEqual(argv[argv.index("-i") + 1], "managed,")
            self.assertEqual(argv[argv.index("-u") + 1], "vpsmith")
            self.assertEqual(
                Path(argv[argv.index("--private-key") + 1]),
                data_dir / "ssh" / "id_ed25519",
            )
            self.assertNotIn("--extra-vars", argv)
            extra_vars = connection_vars(target, data_dir)
            ssh_args = extra_vars.pop("ansible_ssh_args")
            self.assertTrue(ssh_args.startswith(f"-F {os.devnull} "), "no user or system ssh_config applies")
            self.assertIn("StrictHostKeyChecking=accept-new", ssh_args)
            self.assertIn(f'UserKnownHostsFile="{data_dir / "ssh" / "known_hosts"}"', ssh_args)
            self.assertIn("BatchMode=yes", ssh_args)
            self.assertIn("IdentitiesOnly=yes", ssh_args)
            self.assertNotIn("StrictHostKeyChecking=no", ssh_args)
            self.assertEqual(extra_vars.pop("ansible_ssh_transfer_method"), "sftp", "no scp or piped fallback")
            self.assertEqual(extra_vars, {"ansible_host": "127.0.0.1", "ansible_port": 2222})
            self.assertEqual(Path(argv[-1]), playbook)

    def test_ansible_rejects_unsafe_target_values_before_process_invocation(self):
        for host in ("", "host;touch-x", "bad host", "a..b", "fe80::1%eth0", "fe80::1%{{x}}", "fe80::1%$(id)"):
            with self.subTest(host=host), self.assertRaises(AnsibleError):
                AnsibleTarget(host=host, user="vpsmith")
        for user in ("", "user name", "user;id", "user@host"):
            with self.subTest(user=user), self.assertRaises(AnsibleError):
                AnsibleTarget(host="127.0.0.1", user=user)
        for port in (0, 65536, "22", True):
            with self.subTest(port=port), self.assertRaises(AnsibleError):
                AnsibleTarget(host="127.0.0.1", user="vpsmith", port=port)

    def test_connection_values_reach_ansible_only_as_unsafe_data_after_package_values(self):
        recorded = {}

        def execute(argv, **kwargs):
            recorded["argv"], recorded["env"] = list(argv), kwargs["options"].env
            vars_file = Path(next(arg for arg in argv if arg.startswith("@"))[1:])
            recorded["vars"] = vars_file.read_text(encoding="utf-8")
            recorded["config"] = Path(recorded["env"]["ANSIBLE_CONFIG"]).read_text(encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(
                os.environ,
                {"ANSIBLE_LOG_PATH": "/tmp/leak.log", "ANSIBLE_HOME": "/srv/ansible-home", "ANSIBLE_PIPELINING": "no"},
            ),
        ):
            target = AnsibleTarget(host="192.0.2.10", user="vpsmith", port=2200)
            run_playbook(
                PlaybookContext(Path(tmp), target, execute=execute),
                Path("bootstrap.yml"),
                inputs={"ansible_host": "198.51.100.1", "ansible_ssh_transfer_method": "piped", "label": "x"},
            )
        self.assertEqual(sum(arg.startswith("@") for arg in recorded["argv"]), 1)
        self.assertNotIn("192.0.2.10", " ".join(recorded["argv"]))
        self.assertTrue(recorded["vars"].startswith("!unsafe {"))
        self.assertIn('"ansible_host": "192.0.2.10"', recorded["vars"])
        self.assertIn('"ansible_port": 2200', recorded["vars"])
        self.assertIn('"ansible_ssh_args": "-F ', recorded["vars"])
        self.assertNotIn("198.51.100.1", recorded["vars"])
        self.assertIn('"ansible_ssh_transfer_method": "sftp"', recorded["vars"])
        self.assertNotIn("piped", recorded["vars"])
        self.assertEqual(recorded["config"], "")
        self.assertIsNone(recorded["env"]["ANSIBLE_LOG_PATH"])
        self.assertEqual(recorded["env"]["ANSIBLE_HOME"], "/srv/ansible-home")
        self.assertEqual(recorded["env"]["ANSIBLE_PIPELINING"], "True")

    def test_ansible_exit_code_stdout_and_stderr_are_preserved(self):
        expected = subprocess.CompletedProcess(["ansible-playbook"], 4, "tool-out", "tool-err")
        with tempfile.TemporaryDirectory() as tmp:
            target = AnsibleTarget(host="127.0.0.1", user="vpsmith")
            actual = run_playbook(
                PlaybookContext(Path(tmp), target, execute=lambda argv, **kwargs: expected), Path("bootstrap.yml")
            )
        self.assertIs(actual, expected)
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr), (4, "tool-out", "tool-err"))

    def test_bootstrap_playbook_waits_for_cloud_init_and_is_read_only(self):
        playbook_path = Path(__file__).resolve().parents[2] / "automation" / "bootstrap.yml"
        document = yaml.safe_load(playbook_path.read_text(encoding="utf-8"))

        self.assertEqual(len(document), 1)
        play = document[0]
        self.assertFalse(play["gather_facts"])
        tasks = play["tasks"]
        commands = [task["ansible.builtin.raw"] for task in tasks if "ansible.builtin.raw" in task]
        # Bounded wait: a stalled cloud-init must not hold the target lock forever (exit 124 reads as running).
        self.assertIn("timeout 1800 cloud-init status --wait --format json", commands)
        self.assertIn("python3 --version", commands)
        self.assertIn("sudo -n true", commands)
        for task in tasks:
            allowed = {"name", "ansible.builtin.raw", "changed_when", "failed_when", "register"}
            allowed |= {"ansible.builtin.set_fact", "ansible.builtin.assert"}
            self.assertEqual(set(task) - allowed, set(), task["name"])
            if "changed_when" in task:
                self.assertFalse(task["changed_when"])
        read_only = {"raw", "set_fact", "assert", "meta"}
        for task in tasks:
            module = next((key for key in task if key not in {"name", "register", "changed_when", "failed_when"}), "")
            with self.subTest(task=task["name"]):
                self.assertIn(module.split(".")[-1], read_only)
        assertions = next(task for task in tasks if "ansible.builtin.assert" in task)
        joined = " ".join(assertions["ansible.builtin.assert"]["that"])
        self.assertIn("status == 'done'", joined)
        self.assertIn("errors | length == 0", joined)

    def test_production_configuration_never_disables_host_key_checking(self):
        root = Path(__file__).resolve().parents[2]
        production = [
            root / "src" / "vpsmith" / "platform" / "ansible.py",
            root / "src" / "vpsmith" / "platform" / "bootstrap.py",
            root / "automation" / "bootstrap.yml",
        ]
        for path in production:
            self.assertNotIn("StrictHostKeyChecking=no", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
