import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.runner import OperationContext, RunnerError, plan_apply_state, run_operation
from vpsmith.platform.state import load_state, save_state

TARGET = AnsibleTarget("203.0.113.5", "vpsmith", 22)


def write_release(data_dir: Path, package_id: str, version: str, kind="core"):
    package_path = data_dir / "releases" / package_id / version
    (package_path / "ansible").mkdir(parents=True)
    manifest = {
        "schema": 1,
        "id": package_id,
        "kind": kind,
        "version": version,
        "display_name": package_id,
        "inputs": [],
        "secrets": [],
        "persistent_paths": [],
    }
    if kind == "core":
        manifest["platform"] = {"os": "ubuntu", "release": "26.04", "arch": "amd64"}
    else:
        manifest["core"] = "core-test"
        manifest["requires"] = []
    playbooks = ("apply", "validate") if kind == "core" else ("apply", "validate", "remove")
    for name in playbooks:
        (package_path / "ansible" / f"{name}.yml").write_text(
            "---\n- name: noop\n  hosts: all\n  gather_facts: false\n",
            encoding="utf-8",
        )
    if kind == "core":
        (package_path / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")
    (package_path / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return package_path


class FakeExecute:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, stdout="ok\n", stderr="")


class RunnerGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "open" / "project"
        self.addCleanup(self._tmp.cleanup)

    def save(self, **target_kwargs):
        save_state(self.data_dir, State(project_name="project", target=TargetState(host="h", **target_kwargs)))

    def operate(self, package, operation, inputs=None, **tools):
        return run_operation(OperationContext(self.data_dir, TARGET, **tools), package, operation, inputs)

    def test_requires_verified_release_identity(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = yaml_package(self.data_dir / "releases" / "core-test" / "1.0.0")
        with self.assertRaisesRegex(RunnerError, "verified Git release"):
            self.operate(package, "validate")

    def test_requires_package_inside_release_cache(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        object.__setattr__(package, "path", self.data_dir / "elsewhere")
        with self.assertRaisesRegex(RunnerError, "not loaded from"):
            self.operate(package, "validate")

    def test_unsupported_operation_is_rejected(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        with self.assertRaisesRegex(RunnerError, "unsupported operation"):
            self.operate(package, "restore")

    def test_first_core_apply_requires_bootstrap_gate(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        self.save(desired_core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"))
        with self.assertRaisesRegex(RunnerError, "bootstrap"):
            self.operate(package, "apply")

    def test_first_core_apply_takes_any_release_of_the_cloud_init_core(self):
        write_release(self.data_dir, "core-test", "2.0.0")
        newer = released_package(self.data_dir, "core-test", "2.0.0")
        self.save(
            bootstrap_complete=True,
            desired_core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
        )
        planned = plan_apply_state(self.data_dir, newer, {})  # a fixed release needs no new VPS
        self.assertEqual((planned.target.core.version, planned.target.desired_core.version), ("2.0.0", "2.0.0"))
        write_release(self.data_dir, "core-other", "1.0.0")
        other = released_package(self.data_dir, "core-other", "1.0.0")
        with self.assertRaisesRegex(RunnerError, r"the Core the Cloud-init came from \(core-test\)"):
            self.operate(other, "apply")

    def test_core_id_change_is_rejected(self):
        write_release(self.data_dir, "core-b", "1.0.0")
        package = released_package(self.data_dir, "core-b", "1.0.0")
        self.save(
            bootstrap_complete=True,
            core=PackageRef("core-a", "1.0.0", "vpsmith/core-a/1.0.0"),
        )
        with self.assertRaisesRegex(RunnerError, "core id change"):
            self.operate(package, "apply")

    def test_accepted_input_id_roundtrips_through_apply_state(self):
        root = write_release(self.data_dir, "core-test", "1.0.0")
        manifest = yaml.safe_load((root / "module.yaml").read_text())
        manifest["inputs"] = [{"id": "setting", "type": "string"}]
        (root / "module.yaml").write_text(yaml.safe_dump(manifest))
        package = released_package(self.data_dir, "core-test", "1.0.0")
        self.save(bootstrap_complete=True)
        result = self.operate(package, "apply", {"setting": "value"}, execute=FakeExecute())
        self.assertEqual(result.status, "success")
        self.assertEqual(load_state(self.data_dir).target.core.input_values, {"setting": "value"})

    def test_invalid_prospective_state_is_rejected_before_execution(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        self.save(bootstrap_complete=True)
        execute = FakeExecute()
        try:
            with self.assertRaisesRegex(RunnerError, "must be string, integer or boolean"):
                self.operate(package, "apply", {"setting": []}, execute=execute)
        finally:
            self.assertEqual(execute.calls, [])
            self.assertIsNone(load_state(self.data_dir).target.core)

    def test_successful_core_apply_records_ref_and_validates(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        self.save(
            bootstrap_complete=True,
            desired_core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
        )
        execute = FakeExecute()
        result = self.operate(package, "apply", execute=execute)

        self.assertEqual(result.status, "success")
        self.assertEqual(len(execute.calls), 1)
        state = load_state(self.data_dir)
        self.assertEqual(state.target.core.release_tag, "vpsmith/core-test/1.0.0")
        self.assertIn("--private-key", execute.calls[0])

    def test_app_apply_updates_state_and_validates(self):
        write_release(self.data_dir, "app-test", "1.0.0", kind="app")
        package = released_package(self.data_dir, "app-test", "1.0.0")
        self.save(
            bootstrap_complete=True,
            core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
        )
        result = self.operate(package, "apply", {"host": "a.test"}, execute=FakeExecute())

        self.assertEqual(result.status, "success")
        state = load_state(self.data_dir)
        self.assertEqual(
            state.target.apps,
            (PackageRef.with_inputs("app-test", "1.0.0", "vpsmith/app-test/1.0.0", {"host": "a.test"}),),
        )

    def test_failed_playbook_reports_failure_and_writes_log(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        self.save(
            bootstrap_complete=True,
            desired_core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
        )
        result = self.operate(package, "apply", execute=FakeExecute(returncode=3))

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 3)
        self.assertTrue(result.log_path.is_file())
        self.assertIsNone(load_state(self.data_dir).target.core)

    def test_apply_that_prints_a_secret_fails_but_records_the_applied_release(self):
        from dataclasses import replace

        from vpsmith.platform.manifest import SecretSpec

        write_release(self.data_dir, "core-test", "1.0.0")
        package = replace(
            released_package(self.data_dir, "core-test", "1.0.0"), secrets=(SecretSpec("password", "user"),)
        )
        self.save(
            bootstrap_complete=True,
            desired_core=PackageRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
        )

        def execute(argv, *, output_callback, **kwargs):
            output_callback("TASK [Create the admin account]\n")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        result = self.operate(package, "apply", secret_loader=lambda *a: {"password": "admin"}, execute=execute)

        self.assertEqual((result.status, result.exit_code), ("failed", 0))
        self.assertEqual(result.error, "package emitted secret output")
        self.assertEqual(load_state(self.data_dir).target.core.release_tag, "vpsmith/core-test/1.0.0")

    def test_missing_playbook_is_unsupported(self):
        write_release(self.data_dir, "core-test", "1.0.0")
        package = released_package(self.data_dir, "core-test", "1.0.0")
        result = self.operate(package, "logs", execute=FakeExecute())
        self.assertEqual(result.status, "unsupported")


def yaml_package(package_path: Path):
    from vpsmith.platform.manifest import load_package

    return load_package(package_path)


def released_package(data_dir: Path, package_id: str, version: str):
    from dataclasses import replace as _replace

    package = yaml_package(data_dir / "releases" / package_id / version)
    return _replace(package, release_tag=f"vpsmith/{package_id}/{version}", release_commit="a" * 40)


if __name__ == "__main__":
    unittest.main()
