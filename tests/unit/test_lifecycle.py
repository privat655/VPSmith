import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import yaml

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.lifecycle import ApplicationLifecycle, LifecycleError
from vpsmith.platform.manifest import load_package
from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.runner import OperationContext, run_operation
from vpsmith.platform.state import load_state, save_state

TARGET = AnsibleTarget("203.0.113.5", "vpsmith", 22)


def core_ref(package_id="core-test"):
    return PackageRef(package_id, "1.0.0", f"vpsmith/{package_id}/1.0.0")


def app_ref(package_id="app-example", version="1.0.0", **inputs):
    return PackageRef.with_inputs(package_id, version, f"vpsmith/{package_id}/{version}", inputs)


class RecordedLifecycleRunner:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, context, package, operation, inputs=None):
        self.calls.append((package.id, operation, dict(inputs or {})))
        status = self.statuses.pop(0)

        def execute(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0 if status == "success" else 1, "", "")

        recorded = OperationContext(context.data_dir, context.target, execute=execute)
        return run_operation(recorded, package, operation, inputs)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "open" / "project"
        self.addCleanup(self._tmp.cleanup)

    def release(self, package_id: str, version: str, *, core="core-test", requires=()):
        package_path = self.data_dir / "releases" / package_id / version
        (package_path / "ansible").mkdir(parents=True)
        manifest = {
            "schema": 1,
            "id": package_id,
            "kind": "app",
            "version": version,
            "display_name": package_id,
            "core": core,
            "requires": list(requires),
            "inputs": [
                {"id": "host", "type": "string", "required": True},
                {"id": "retention_days", "type": "integer", "default": 7},
                {"id": "enabled", "type": "boolean", "default": False},
            ],
            "secrets": [],
            "persistent_paths": [],
        }
        for name in ("apply", "validate", "remove"):
            (package_path / "ansible" / f"{name}.yml").write_text("---\n- name: noop\n", encoding="utf-8")
        (package_path / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        return replace(
            load_package(package_path),
            release_tag=f"vpsmith/{package_id}/{version}",
            release_commit="a" * 40,
        )

    def save(self, core=None, apps=()):
        save_state(
            self.data_dir,
            State(
                project_name="project",
                target=TargetState(host="h", bootstrap_complete=True, core=core, apps=tuple(apps)),
            ),
        )

    def test_plan_apply_requires_installed_core(self):
        package = self.release("app-example", "1.0.0")
        self.save()
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET)
        with self.assertRaisesRegex(LifecycleError, "no core is installed"):
            lifecycle.plan(package, "apply", inputs={"host": "a.test"})

    def test_plan_apply_requires_matching_core(self):
        package = self.release("app-example", "1.0.0", core="other-core")
        self.save(core=core_ref())
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET)
        with self.assertRaisesRegex(LifecycleError, "requires core other-core"):
            lifecycle.plan(package, "apply")

    def test_plan_apply_requires_missing_app_dependencies(self):
        package = self.release("app-example", "1.0.0", requires=("db",))
        self.save(core=core_ref())
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET)
        with self.assertRaisesRegex(LifecycleError, "missing app db"):
            lifecycle.plan(package, "apply")

    def test_plan_apply_merges_previous_inputs_and_defaults(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref(), apps=(app_ref(retention_days=30, enabled=True),))
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET)

        plan = lifecycle.plan(package, "apply", inputs={"host": "b.test"})

        self.assertEqual(
            plan.input_values,
            {"host": "b.test", "retention_days": 30, "enabled": True},
        )

    def test_apply_runs_apply_then_validate_and_saves_ref(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref())
        runner = RecordedLifecycleRunner(["success", "success"])
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=runner)

        result = lifecycle.run(package, "apply", inputs={"host": "a.test", "retention_days": 14})

        self.assertEqual(result.status, "success")
        self.assertEqual([call[1] for call in runner.calls], ["apply", "validate"])
        state = load_state(self.data_dir)
        self.assertEqual(
            state.target.apps,
            (app_ref(host="a.test", retention_days=14, enabled=False),),
        )

    def test_apply_failure_stops_before_validate(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref())
        runner = RecordedLifecycleRunner(["failed"])
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=runner)

        result = lifecycle.run(package, "apply", inputs={"host": "a.test"})

        self.assertEqual(result.status, "failed")
        self.assertEqual(len(runner.calls), 1)
        state = load_state(self.data_dir)
        self.assertEqual(state.target.apps, ())

    def test_remove_requires_destructive_confirmation(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref(), apps=(app_ref(),))
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=RecordedLifecycleRunner(["success"]))
        with self.assertRaisesRegex(LifecycleError, "destructive confirmation"):
            lifecycle.run(package, "remove")

    def test_remove_blocked_while_dependency_requires_it(self):
        self.release("dependent-app", "1.0.0", requires=("app-example",))
        package = self.release("app-example", "1.0.0")
        self.save(
            core=core_ref(),
            apps=(app_ref("app-example"), app_ref("dependent-app")),
        )
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=RecordedLifecycleRunner(["success"]))
        with self.assertRaisesRegex(LifecycleError, "required by installed application dependent-app"):
            lifecycle.run(package, "remove", destructive_confirmed=True)

    def test_remove_succeeds_and_updates_state(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref(), apps=(app_ref(),))
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=RecordedLifecycleRunner(["success"]))

        result = lifecycle.run(package, "remove", destructive_confirmed=True)

        self.assertEqual(result.status, "success")
        self.assertEqual(load_state(self.data_dir).target.apps, ())

    def test_operation_on_uninstalled_app_is_rejected(self):
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref())
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=RecordedLifecycleRunner(["success"]))
        with self.assertRaisesRegex(LifecycleError, "not installed"):
            lifecycle.run(package, "start")

    def test_version_mismatch_between_installed_and_release_is_rejected(self):
        self.release("app-example", "2.0.0")
        package = self.release("app-example", "1.0.0")
        self.save(core=core_ref(), apps=(app_ref("app-example", "2.0.0"),))
        lifecycle = ApplicationLifecycle(self.data_dir, TARGET, operation_runner=RecordedLifecycleRunner(["success"]))
        with self.assertRaisesRegex(LifecycleError, "installed version is 2.0.0"):
            lifecycle.run(package, "start")


if __name__ == "__main__":
    unittest.main()
