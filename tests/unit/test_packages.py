import tempfile
import unittest
from pathlib import Path

import yaml

from vpsmith.platform.manifest import (
    InputSpec,
    PackageError,
    adopt_example,
    discover_packages,
    load_package,
    matches,
    resolve_inputs,
    working_packages,
)
from vpsmith.platform.releases import release_tag

CORE_MANIFEST = {
    "schema": 1,
    "id": "core-test",
    "kind": "core",
    "version": "1.0.0",
    "display_name": "Core Test",
    "platform": {"os": "ubuntu", "release": "26.04", "arch": "amd64"},
    "inputs": [{"id": "domain", "type": "string", "required": True}],
    "secrets": [{"id": "token", "source": "generated"}],
    "persistent_paths": ["/srv/core"],
}
CORE_FILES = ("ansible/apply.yml", "ansible/validate.yml", "cloud-init.yaml.j2")
APP_FILES = ("ansible/apply.yml", "ansible/validate.yml", "ansible/remove.yml")


def write_package(root: Path, manifest: dict, files=CORE_FILES, extra=()):
    package = root / manifest["id"]
    (package / "ansible").mkdir(parents=True)
    for relative in (*files, *extra):
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\n- name: x\n", encoding="utf-8")
    (package / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return package


class LoadPackageTests(unittest.TestCase):
    def test_minimal_core_package_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_package(root, CORE_MANIFEST)
            package = load_package(root / "core-test")
            self.assertEqual(package.id, "core-test")
            self.assertEqual(package.kind, "core")
            self.assertEqual(package.persistent_paths, ("/srv/core",))
            self.assertEqual(package.release_tag, None)

    def test_missing_required_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_package(root, CORE_MANIFEST, files=("ansible/apply.yml",))
            with self.assertRaisesRegex(PackageError, "requires"):
                load_package(root / "core-test")

    def test_an_unknown_field_can_mean_that_the_package_needs_a_newer_studio(self):
        item = CORE_MANIFEST["inputs"][0]
        secret = CORE_MANIFEST["secrets"][0]
        for change in ({"future": 1}, {"inputs": [{**item, "future": 1}]}, {"secrets": [{**secret, "future": 1}]}):
            with self.subTest(change), tempfile.TemporaryDirectory() as tmp:
                package = write_package(Path(tmp), {**CORE_MANIFEST, **change})
                with self.assertRaisesRegex(PackageError, r"fields: future\. Update Studio if the package needs"):
                    load_package(package)

    def test_app_requires_remove_and_forbids_cloud_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = dict(CORE_MANIFEST, id="app-test", kind="app", core="core-test")
            del app["platform"]
            app["requires"] = []
            write_package(root, app, files=APP_FILES + ("cloud-init.yaml.j2",))
            with self.assertRaisesRegex(PackageError, "cloud-init"):
                load_package(root / "app-test")

    def test_backup_contract_requires_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = dict(CORE_MANIFEST, backup_artifact_paths=["/srv/artifact.tar"])
            write_package(root, manifest)
            with self.assertRaisesRegex(PackageError, "together"):
                load_package(root / "core-test")

    def test_backup_contract_with_playbook_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = dict(
                CORE_MANIFEST,
                id="backup-core",
                backup_artifact_paths=["/srv/artifact.tar.zst"],
            )
            write_package(root, manifest, extra=("ansible/backup.yml",))
            package = load_package(root / "backup-core")
            self.assertEqual(package.backup_artifact_paths, ("/srv/artifact.tar.zst",))

    def test_symlink_escaping_package_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = write_package(root, CORE_MANIFEST)
            outside = root / "outside"
            outside.mkdir()
            (package / "ansible" / "evil.yml").symlink_to(outside / "target.yml")
            with self.assertRaisesRegex(PackageError, "symlink must be relative"):
                load_package(package)


class InputContractTests(unittest.TestCase):
    def test_variable_ids_cannot_reach_ansible_or_platform_names(self):
        rejected = (
            "ansible_host",
            "ansible_ssh_args",
            "vpsmith_ssh_port",
            "__vpsmith_github_pat",
            "hostvars",
            "omit",
            "Upper",
            "with-dash",
            "_private",
            "9lives",
        )
        for field, spec in (("inputs", {"type": "string"}), ("secrets", {"source": "user"})):
            for value in rejected:
                with self.subTest(field=field, id=value), tempfile.TemporaryDirectory() as tmp:
                    write_package(Path(tmp), dict(CORE_MANIFEST, id="ids-core", **{field: [{"id": value, **spec}]}))
                    with self.assertRaisesRegex(PackageError, "reserved|must match"):
                        load_package(Path(tmp) / "ids-core")
        with tempfile.TemporaryDirectory() as tmp:
            write_package(
                Path(tmp),
                dict(
                    CORE_MANIFEST,
                    id="ids-core",
                    inputs=[{"id": "base_domain", "type": "string"}],
                    secrets=[{"id": "db_password_2", "source": "generated"}],
                ),
            )
            self.assertEqual(load_package(Path(tmp) / "ids-core").secrets[0].id, "db_password_2")

    def test_choice_inputs_require_non_empty_string_choices(self):
        cases = [
            {"id": "x", "type": "choice", "choices": []},
            {"id": "x", "type": "choice", "choices": ["a", 2]},
            {"id": "x", "type": "string", "choices": ["a"]},
        ]
        for raw in cases:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = dict(CORE_MANIFEST, id="input-core", inputs=[raw])
                write_package(root, manifest)
                with self.assertRaises(PackageError):
                    load_package(root / "input-core")

    def test_defaults_must_match_input_type(self):
        cases = [
            {"id": "x", "type": "string", "default": 3},
            {"id": "x", "type": "integer", "default": "3"},
            {"id": "x", "type": "boolean", "default": "yes"},
            {"id": "x", "type": "choice", "choices": ["a"], "default": "b"},
        ]
        for raw in cases:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = dict(CORE_MANIFEST, id="default-core", inputs=[raw])
                write_package(root, manifest)
                with self.assertRaisesRegex(PackageError, "default"):
                    load_package(root / "default-core")

    def test_a_pattern_belongs_to_a_text_that_a_person_enters_and_covers_the_whole_text(self):
        def loaded(**changes):
            with tempfile.TemporaryDirectory() as tmp:
                write_package(Path(tmp), {**CORE_MANIFEST, **changes})
                return load_package(Path(tmp) / "core-test")

        entered = {"id": "domain", "type": "string", "pattern": "[a-z]+"}
        password = {"id": "password", "source": "user", "pattern": ".{12,}"}
        package = loaded(inputs=[entered], secrets=[password])
        [domain], [secret] = package.inputs, package.secrets
        self.assertEqual([matches(domain, value) for value in ("abc", "abc1", "")], [True, False, False])
        self.assertEqual([matches(secret, value) for value in ("long enough!", "short")], [True, False])
        self.assertTrue(matches(InputSpec("free", "string", False), "anything"))
        for changes, error in (
            ({"inputs": [{**entered, "pattern": "["}]}, "not a valid regular expression"),
            ({"inputs": [{**entered, "default": "A"}]}, "default does not match its pattern"),
            ({"inputs": [{**entered, "type": "integer"}]}, "only allowed for string inputs and user secrets"),
            ({"secrets": [{**password, "source": "generated"}]}, "only allowed for string inputs and user secrets"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(PackageError, error):
                loaded(**changes)

    def test_valid_boolean_and_choice_defaults_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = dict(
                CORE_MANIFEST,
                id="ok-core",
                inputs=[
                    {"id": "flag", "type": "boolean", "default": True},
                    {"id": "mode", "type": "choice", "choices": ["a"], "default": "a"},
                ],
            )
            write_package(root, manifest)
            package = load_package(root / "ok-core")
            self.assertEqual([item.default for item in package.inputs], [True, "a"])

    def test_an_emptied_input_falls_back_to_its_default_or_to_no_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = [
                {"id": "domain", "type": "string", "required": True},
                {"id": "paths", "type": "string", "default": ""},
                {"id": "port", "type": "integer"},
            ]
            write_package(root, dict(CORE_MANIFEST, inputs=inputs))
            package = load_package(root / "core-test")
            saved = {"domain": "a.test", "paths": "/webhook/open", "port": 8080}
            self.assertEqual(resolve_inputs(package, {}, saved), saved)
            self.assertEqual(
                resolve_inputs(package, {"paths": None, "port": None}, saved), {"domain": "a.test", "paths": ""}
            )
            with self.assertRaisesRegex(PackageError, "required input domain"):
                resolve_inputs(package, {"domain": None}, saved)


class PersistentPathTests(unittest.TestCase):
    def test_rejects_broad_relative_and_non_canonical_paths(self):
        cases = ["/", "/etc", "srv/data", "/srv/../etc", "/srv/data/", "//srv/data"]
        # Restore and remove delete these paths as root: whole trees or shared system directories never qualify.
        cases += ["/home", "/root", "/srv", "/opt", "/bin", "/var/lib", "/etc/ssh", "/usr/local"]
        cases += ["/boot/efi", "/proc/self", "/sys/fs", "/dev/shm", "/run/user", "/srv/vpsmith"]
        # Homes, login keys and system configuration are shared, whatever their depth.
        cases += ["/home/app/data", "/home/vpsmith", "/root/.ssh", "/etc/passwd", "/etc/apt", "/etc/containers/systemd"]
        cases += ["/var/lib/containers", "/var/lib/systemd", "/tmp/app/data", "/usr/local/app"]
        # Shared container storage as a whole, and anything in package-manager, systemd or cloud-init state.
        cases += ["/var/lib/containers/storage", "/var/lib/containers/storage/volumes", "/var/lib/docker/volumes"]
        cases += ["/var/lib/dpkg/info", "/var/lib/apt/lists", "/var/lib/systemd/linger", "/var/lib/cloud/instance"]
        for value in cases:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = dict(CORE_MANIFEST, id="path-core", persistent_paths=[value])
                write_package(root, manifest)
                with self.assertRaises(PackageError):
                    load_package(root / "path-core")

    def test_narrow_application_paths_are_accepted(self):
        accepted = ("/srv/vpsmith/app/data", "/srv/app", "/opt/app/data", "/var/lib/app", "/var/lib/containers/x/y")
        for value in (*accepted, "/var/lib/containers/storage/volumes/app"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_package(root, dict(CORE_MANIFEST, id="path-core", persistent_paths=[value]))
                self.assertEqual(load_package(root / "path-core").persistent_paths, (value,))

    def test_duplicate_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = dict(CORE_MANIFEST, id="dup-core", persistent_paths=["/srv/a", "/srv/a"])
            write_package(root, manifest)
            with self.assertRaisesRegex(PackageError, "duplicate"):
                load_package(root / "dup-core")


class WorkingCopyTests(unittest.TestCase):
    def test_working_packages_discover_valid_packages_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            write_package(repo / "packages", CORE_MANIFEST)
            broken = dict(CORE_MANIFEST, id="broken")
            package = repo / "packages" / "broken"
            package.mkdir(parents=True)
            (package / "module.yaml").write_text("schema: 9\n", encoding="utf-8")
            self.assertEqual([item.id for item in working_packages(repo)], ["core-test"])

    def test_discover_packages_returns_empty_for_missing_root(self):
        self.assertEqual(discover_packages(Path("/nonexistent")), ())

    def test_adopt_example_copies_package_into_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp) / "examples"
            repo = Path(tmp) / "repo"
            (repo / "packages").mkdir(parents=True)
            write_package(source_root, CORE_MANIFEST)
            adopted = adopt_example(source_root / "core-test", repo)
            self.assertEqual(adopted.id, "core-test")
            self.assertTrue((repo / "packages" / "core-test" / "module.yaml").is_file())
            with self.assertRaisesRegex(PackageError, "already exists"):
                adopt_example(source_root / "core-test", repo)

    def test_adopt_rejects_persistent_path_overlap_with_existing_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp) / "examples"
            repo = Path(tmp) / "repo"
            write_package(repo / "packages", CORE_MANIFEST)
            (repo / "packages").mkdir(parents=True, exist_ok=True)
            incoming = dict(CORE_MANIFEST, id="incoming")
            write_package(source_root, incoming)
            with self.assertRaisesRegex(PackageError, "overlap"):
                adopt_example(source_root / "incoming", repo)


class ReleaseTagTests(unittest.TestCase):
    def test_release_tag_format(self):
        self.assertEqual(release_tag("core", "1.2.3"), "vpsmith/core/1.2.3")


if __name__ == "__main__":
    unittest.main()
