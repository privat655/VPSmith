import tempfile
import unittest
from pathlib import Path

from vpsmith.platform.checks import ModelError
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.state import StateError, load_state, save_state


def ref(package_id="app", version="1.0.0", **inputs):
    return PackageRef(package_id, version, f"vpsmith/{package_id}/{version}", inputs)


class PackageRefTests(unittest.TestCase):
    def test_release_tag_must_match_id_and_version(self):
        with self.assertRaisesRegex(ModelError, "release tag must be"):
            PackageRef("app", "1.0.0", "vpsmith/other/1.0.0")

    def test_ids_and_versions_must_be_safe_segments(self):
        for value in ("../escape", "", " ", "a/b", ".", ".."):
            with self.subTest(value=value), self.assertRaises(ModelError):
                PackageRef(value, "1.0.0", f"vpsmith/{value}/1.0.0")

    def test_inputs_accept_mapping_or_pairs_and_sort_deterministically(self):
        from_map = PackageRef.with_inputs("app", "1.0.0", "vpsmith/app/1.0.0", {"b": 2, "a": "x"})
        from_pairs = PackageRef("app", "1.0.0", "vpsmith/app/1.0.0", (("b", 2), ("a", "x")))
        self.assertEqual(from_map.inputs, (("a", "x"), ("b", 2)))
        self.assertEqual(from_map.input_values, {"a": "x", "b": 2})
        self.assertEqual(from_map, from_pairs)

    def test_rejects_empty_input_keys_and_invalid_value_types(self):
        with self.assertRaises(ModelError):
            PackageRef.with_inputs("app", "1.0.0", "vpsmith/app/1.0.0", {" ": 1})
        with self.assertRaises(ModelError):
            PackageRef.with_inputs("app", "1.0.0", "vpsmith/app/1.0.0", {"x": [1]})
        with self.assertRaises(ModelError):
            PackageRef.with_inputs("app", "1.0.0", "vpsmith/app/1.0.0", {"x": None})

    def test_saved_input_ids_cannot_reach_ansible_or_platform_names(self):
        """State (also from an imported B2 file) passes inputs as extra-vars; they must stay data keys."""
        for key in ("ansible_ssh_common_args", "ansible_host", "vpsmith_ssh_port", "hostvars", "Upper", "a-b"):
            with self.subTest(key=key), self.assertRaisesRegex(ModelError, "reserved|must match"):
                PackageRef.from_dict(
                    {"id": "app", "version": "1.0.0", "release_tag": "vpsmith/app/1.0.0", "inputs": {key: "x"}}
                )

    def test_dict_roundtrip_rejects_unknown_and_missing_fields(self):
        raw = ref("app", "1.2.3", host="x").to_dict()
        self.assertEqual(PackageRef.from_dict(raw), ref("app", "1.2.3", host="x"))
        with self.assertRaises(ModelError):
            PackageRef.from_dict({**raw, "extra": 1})
        with self.assertRaises(ModelError):
            PackageRef.from_dict({"id": "app", "version": "1.0.0"})


class TargetStateTests(unittest.TestCase):
    def test_saved_connection_values_follow_the_ansible_rule(self):
        """An imported B2 state reaches Ansible as connection values; templates or zone ids never load."""
        for host in ("fe80::1%{{ lookup('pipe','id') }}", "fe80::1%eth0", "a b", "h;x", "x" * 254):
            with self.subTest(host=host), self.assertRaises(ModelError):
                TargetState.from_dict({"host": host})
        for user in ("{{x}}", "a b", "user@host"):
            with self.subTest(user=user), self.assertRaises(ModelError):
                TargetState.from_dict({"host": "203.0.113.10", "user": user})
        for host in ("203.0.113.10", "2001:db8::1", "vps.example.org", "vps.example.org."):
            self.assertEqual(TargetState(host=host).host, host)

    def test_target_defaults_and_validation(self):
        target = TargetState(host="203.0.113.10")
        self.assertEqual((target.user, target.port, target.bootstrap_complete), ("vpsmith", 22, False))
        for kwargs in (
            {"host": ""},
            {"host": "h", "port": 0},
            {"host": "h", "port": True},
            {"host": "h", "bootstrap_complete": "yes"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ModelError):
                TargetState(**kwargs)

    def test_apps_must_be_unique_package_refs(self):
        with self.assertRaisesRegex(ModelError, "unique"):
            TargetState(host="h", apps=(ref(), ref()))

    def test_dict_roundtrip(self):
        target = TargetState(
            host="vps.example",
            user="root",
            port=2222,
            bootstrap_complete=True,
            desired_core=ref("core", "2.0.0"),
            core=ref("core", "2.0.0"),
            apps=(ref("app"),),
        )
        self.assertEqual(TargetState.from_dict(target.to_dict()), target)


class StateTests(unittest.TestCase):
    def test_project_name_is_required(self):
        with self.assertRaises(TypeError):
            State()
        with self.assertRaisesRegex(ModelError, "project name"):
            State(project_name="")

    def test_full_roundtrip(self):
        state = State(
            project_name="alpha",
            source=GitSource("github", "owner", "repo"),
            target=TargetState(host="h", core=ref("core")),
        )
        self.assertEqual(State.from_dict(state.to_dict()), state)

    def test_local_source_roundtrip_has_no_remote_fields(self):
        state = State(project_name="local", source=GitSource("local"))
        self.assertEqual(state.to_dict()["source"], {"kind": "local"})
        self.assertEqual(State.from_dict(state.to_dict()), state)

    def test_source_rejects_unknown_kinds_and_wrong_fields(self):
        for raw in (
            {"kind": "other"},
            {"kind": "local", "repository": "unexpected"},
            {"kind": "github", "username": "owner"},
        ):
            with self.subTest(raw=raw):
                state = State(project_name="a").to_dict()
                state["source"] = raw
                with self.assertRaises(ModelError):
                    State.from_dict(state)

    def test_schema_mismatch_is_rejected(self):
        raw = State(project_name="a").to_dict()
        raw["schema"] = 99
        with self.assertRaisesRegex(ModelError, "schema"):
            State.from_dict(raw)

    def test_previous_schema_is_not_migrated(self):
        with self.assertRaisesRegex(ModelError, "schema"):
            State.from_dict({"schema": 1, "project_name": "a", "github": None, "target": None})


class StateStorageTests(unittest.TestCase):
    def test_save_and_load_roundtrip_with_restrictive_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "open" / "alpha"
            state = State(project_name="alpha", target=TargetState(host="h"))
            save_state(data_dir, state)
            path = data_dir / "state.json"
            self.assertEqual(load_state(data_dir), state)
            self.assertLessEqual(path.stat().st_mode & 0o777, 0o600)

    def test_missing_state_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(StateError):
            load_state(Path(tmp) / "missing")

    def test_corrupt_state_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "state.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(StateError):
                load_state(data_dir)


if __name__ == "__main__":
    unittest.main()
