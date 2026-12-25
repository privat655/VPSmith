import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from vpsmith.platform.secrets import (
    SecretsError,
    ensure_local_age_identity,
    ensure_secret_values,
    load_optional_secrets,
    load_secrets,
    redact_output,
    temporary_vars,
)


class _UnsafeLoader(yaml.SafeLoader):
    pass


def _construct_unsafe(loader, node):
    # As Ansible does: the tagged node is resolved again as if it were unquoted ("123" -> 123).
    resolved = copy.copy(node)
    resolved.tag = loader.resolve(type(node), node.value, (True, False))
    return loader.construct_object(resolved, deep=True)


_UnsafeLoader.add_constructor("!unsafe", _construct_unsafe)


class SecretsTests(unittest.TestCase):
    def test_optional_secret_read_allows_not_yet_created_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            for requested in ((), ("generated_key",)):
                self.assertEqual(
                    load_optional_secrets(
                        Path(tmp), requested, execute=lambda argv: self.fail("no age process needed")
                    ),
                    {},
                )

    def test_optional_secret_read_returns_only_saved_requested_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "secrets.age").write_bytes(b"synthetic ciphertext")

            def execute(argv):
                self.assertEqual(argv[:2], ["age", "--decrypt"])
                return subprocess.CompletedProcess(argv, 0, '{"a":"1","b":"2"}', "")

            self.assertEqual(load_optional_secrets(data_dir, ("a", "b", "c"), execute=execute), {"a": "1", "b": "2"})

    def test_local_identity_is_generated_atomically_validated_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            calls = []

            def execute(argv):
                calls.append(list(argv))
                if "-o" in argv:
                    output = Path(argv[argv.index("-o") + 1])
                    self.assertNotEqual(output, data_dir / "age" / "identity.txt")
                    output.write_text("AGE-SECRET-KEY-SYNTHETIC\n", encoding="utf-8")
                    os.chmod(output, 0o644)
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return subprocess.CompletedProcess(argv, 0, "age1syntheticrecipient\n", "")

            identity = ensure_local_age_identity(data_dir, execute=execute)
            self.assertEqual(identity, data_dir / "age" / "identity.txt")
            self.assertEqual(identity.stat().st_mode & 0o777, 0o600)
            self.assertEqual(identity.read_text(encoding="utf-8"), "AGE-SECRET-KEY-SYNTHETIC\n")
            self.assertFalse(list(identity.parent.glob(".identity-*")))

            ensure_local_age_identity(data_dir, execute=execute)
            self.assertEqual(sum("-o" in call for call in calls), 1)
            self.assertEqual(sum("-y" in call for call in calls), 2)

    def test_existing_malformed_identity_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            identity = data_dir / "age" / "identity.txt"
            identity.parent.mkdir()
            identity.write_text("malformed-existing\n", encoding="utf-8")

            def execute(argv):
                self.assertIn("-y", argv)
                return subprocess.CompletedProcess(argv, 1, "", "private diagnostic")

            with self.assertRaisesRegex(SecretsError, "derive"):
                ensure_local_age_identity(data_dir, execute=execute)
            self.assertEqual(identity.read_text(encoding="utf-8"), "malformed-existing\n")

    def test_identity_generation_refuses_orphaned_secrets_and_normalizes_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            data_dir.mkdir(exist_ok=True)
            (data_dir / "secrets.age").write_text("ciphertext", encoding="utf-8")
            with self.assertRaisesRegex(SecretsError, "without a local age identity"):
                ensure_local_age_identity(data_dir, execute=lambda argv: self.fail("must not generate"))

        with tempfile.TemporaryDirectory() as tmp:

            def failed(_argv):
                raise OSError("sensitive process detail")

            with self.assertRaises(SecretsError) as raised:
                ensure_local_age_identity(Path(tmp), execute=failed)
            self.assertNotIn("sensitive process detail", str(raised.exception))

    def test_temporary_vars_are_0600_and_removed_even_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            captured = None
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with temporary_vars(data_dir, {"port": 443}, {"token": "synthetic-secret"}) as path:
                    captured = path
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(
                        yaml.load(path.read_text(encoding="utf-8"), Loader=_UnsafeLoader),
                        {"port": 443, "token": "synthetic-secret"},
                    )
                    raise RuntimeError("boom")
            self.assertIsNotNone(captured)
            self.assertFalse(captured.exists())

    def test_temporary_vars_are_one_unsafe_mapping_that_keeps_every_value_and_type(self):
        values = {
            "text": "{{ lookup('env', 'HOME') }}\u00e4\"'\\",
            "count": 3,
            "flag": False,
            "vpsmith_paths": ["/srv/a", "{% raw %}", "007"],
            # Each changes type or value when resolved as an unquoted scalar.
            "digits": "123456789012",
            "octal": "0123456789",
            "hex": "0x1F",
            "word": "true",
            "empty": "null",
            "date": "2026-10-18",
        }
        with tempfile.TemporaryDirectory() as tmp:
            with temporary_vars(Path(tmp), values, {"token": "123456789012"}) as path:
                content = path.read_text(encoding="utf-8")
                self.assertEqual(yaml.load(content, Loader=_UnsafeLoader), {**values, "token": "123456789012"})
                self.assertTrue(content.startswith("!unsafe {"))
                self.assertEqual(content.count("!unsafe"), 1)

    def test_temporary_vars_reject_nested_package_values(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SecretsError):
            with temporary_vars(Path(tmp), {"nested": ["x"]}, {}):
                pass

    def test_load_secrets_uses_age_and_returns_only_requested_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "age").mkdir()
            (data_dir / "age" / "identity.txt").write_text("synthetic-identity", encoding="utf-8")
            (data_dir / "secrets.age").write_text("synthetic-ciphertext", encoding="utf-8")
            calls = []

            def execute(argv):
                calls.append(list(argv))
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout='{"token":"synthetic-secret","unused":"other"}',
                    stderr="",
                )

            values = load_secrets(data_dir, ("token",), execute=execute)
            self.assertEqual(values, {"token": "synthetic-secret"})
            self.assertEqual(
                calls,
                [
                    [
                        "age",
                        "--decrypt",
                        "--identity",
                        str(data_dir / "age" / "identity.txt"),
                        str(data_dir / "secrets.age"),
                    ]
                ],
            )

    def test_generated_secret_is_created_without_being_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "age").mkdir()
            (data_dir / "age" / "identity.txt").write_text("synthetic-identity", encoding="utf-8")
            captured = {}

            def execute(argv):
                if argv[0] == "age-keygen":
                    return subprocess.CompletedProcess(argv, 0, stdout="age1syntheticrecipient\n", stderr="")
                if argv[0] == "age":
                    plain = Path(argv[-1])
                    captured.update(json.loads(plain.read_text(encoding="utf-8")))
                    Path(argv[argv.index("--output") + 1]).write_text("synthetic-ciphertext", encoding="utf-8")
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                self.fail(f"unexpected command: {argv}")

            result = ensure_secret_values(
                data_dir,
                {"user_secret": "synthetic-user-value"},
                ("generated_secret",),
                execute=execute,
            )

            self.assertIsNone(result)
            self.assertEqual(captured["user_secret"], "synthetic-user-value")
            self.assertIsInstance(captured["generated_secret"], str)
            self.assertGreaterEqual(len(captured["generated_secret"]), 32)
            self.assertNotEqual(captured["generated_secret"], "synthetic-user-value")
            self.assertEqual((data_dir / "secrets.age").stat().st_mode & 0o777, 0o600)

    def test_redaction_detects_and_removes_secret_output(self):
        redacted, leaked = redact_output("token=synthetic-secret\n", {"token": "synthetic-secret"})
        self.assertTrue(leaked)
        self.assertEqual(redacted, "token=[REDACTED]\n")
        self.assertNotIn("synthetic-secret", redacted)


class RedactionTests(unittest.TestCase):
    def test_secret_values_are_redacted_also_in_json_escaped_form(self):
        secret = 'pa"ss\\word-\u00e4'
        for line in (f"raw {secret}", json.dumps({"msg": secret}), json.dumps({"msg": secret}, ensure_ascii=False)):
            with self.subTest(line=line):
                text, leaked = redact_output(line, {"admin_password": secret})
                self.assertTrue(leaked)
                self.assertNotIn("word", text)


if __name__ == "__main__":
    unittest.main()
