import unittest

from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS, classify_bootstrap, classify_failure
from vpsmith.platform.model import GitSource, State, TargetState
from vpsmith.platform.overview import setup_steps


def state(*, source=True, target=None):
    return State(
        project_name="p",
        source=GitSource(kind="local") if source else None,
        target=target,
    )


def target(*, bootstrap=False, core=False, apps=False):
    from vpsmith.platform.model import PackageRef

    return TargetState(
        host="203.0.113.10",
        bootstrap_complete=bootstrap,
        core=PackageRef.with_inputs("core-x", "1.0.0", "vpsmith/core-x/1.0.0", {}) if core else None,
        apps=(PackageRef.with_inputs("app-y", "1.0.0", "vpsmith/app-y/1.0.0", {}),) if apps else (),
    )


class SetupStepsTests(unittest.TestCase):
    def assert_steps(self, steps, *statuses):
        self.assertEqual([name for name, _status in steps], ["source", "core", "server", "connect", "install"])
        self.assertEqual([status for _name, status in steps], list(statuses))

    def test_the_first_step_that_is_not_done_is_active(self):
        self.assert_steps(setup_steps(state(source=False), False), "active", "open", "open", "open", "open")
        self.assert_steps(setup_steps(state(), False), "done", "active", "open", "open", "open")
        self.assert_steps(setup_steps(state(), True), "done", "done", "active", "open", "open")
        self.assert_steps(setup_steps(state(target=target()), True), "done", "done", "done", "active", "open")
        connected = state(target=target(bootstrap=True))
        self.assert_steps(setup_steps(connected, True), "done", "done", "done", "done", "active")

    def test_an_adopted_server_without_a_core_version_goes_back_to_the_core_step(self):
        self.assert_steps(setup_steps(state(target=target()), False), "done", "active", "done", "open", "open")

    def test_a_new_server_for_an_installed_core_only_needs_the_connection(self):
        moved = state(target=target(core=True, apps=True))
        self.assert_steps(setup_steps(moved, False), "done", "done", "done", "active", "done")

    def test_no_steps_are_left_when_the_core_is_installed(self):
        self.assertEqual(setup_steps(state(target=target(bootstrap=True, core=True)), False), ())


class BootstrapClassificationTests(unittest.TestCase):
    def test_known_failures_map_to_hints(self):
        cases = {
            "HOST KEY CHANGED": "host_key",
            "Permission denied (publickey).": "auth",
            "Could not resolve host: vps.example": "unreachable",
            "status=running": "cloud_init_running",
            "cloud-init is not in a clean done state": "cloud_init_failed",
            "python3: command not found": "python_missing",
            "sudo: a password is required": "sudo_password",
            "sudo: interactive authentication is required": "sudo_password",
        }
        for output, kind in cases.items():
            self.assertEqual(classify_bootstrap(output), kind)
            self.assertTrue(BOOTSTRAP_HINTS[kind])

    def test_recap_counter_and_running_cloud_init_are_not_unreachable(self):
        recap = "PLAY RECAP ***\nmanaged : ok=1 changed=0 unreachable=0 failed=1\n"
        running = 'fatal: [managed]: FAILED! => {"msg": "cloud-init is not in a clean done state: status=running"}\n'
        self.assertEqual(classify_bootstrap(running + recap), "cloud_init_running")
        unreachable = "fatal: [managed]: UNREACHABLE! => {}\nmanaged : ok=0 changed=0 unreachable=1 failed=0\n"
        self.assertEqual(classify_bootstrap(unreachable), "unreachable")
        self.assertEqual(classify_bootstrap(recap), "unknown")

    def test_unknown_output(self):
        self.assertEqual(classify_bootstrap("something else"), "unknown")


class FailureClassificationTests(unittest.TestCase):
    RECAP = "PLAY RECAP ***\nmanaged : ok=3 changed=0 unreachable=0 failed=1\n"

    def test_connection_failures_of_any_run_are_named(self):
        cases = {
            'fatal: [managed]: UNREACHABLE! => {"msg": "Host key verification failed."}': "host_key",
            "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @": "host_key",
            'fatal: [managed]: UNREACHABLE! => {"msg": "vpsmith@203.0.113.5: Permission denied (publickey)."}': "auth",
            'fatal: [managed]: UNREACHABLE! => {"msg": "port 22: Connection refused"}': "unreachable",
            'fatal: [managed]: FAILED! => {"msg": "Missing sudo password"}': "sudo_password",
        }
        for output, kind in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(classify_failure(output), kind)
                self.assertTrue(BOOTSTRAP_HINTS[kind])

    def test_task_failures_are_left_to_the_package(self):
        for task in (
            'fatal: [managed]: FAILED! => {"msg": "curl: (7) Failed to connect to port 8443: Connection refused"}',
            'fatal: [managed]: FAILED! => {"msg": "[Errno 13] Permission denied: \'/srv/demo/data\'"}',
            'fatal: [managed]: FAILED! => {"msg": "Could not resolve host \'registry.example.com\'"}',
        ):
            with self.subTest(task=task):
                self.assertIsNone(classify_failure(task + "\n" + self.RECAP))


if __name__ == "__main__":
    unittest.main()
