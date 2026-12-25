import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "http"))

from support import fake_age_tools

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.runner import OperationContext, RunnerError, run_operation
from vpsmith.platform.state import load_state, save_state

MODULE = (
    "schema: 1\nid: core-x\nkind: core\nversion: 1.0.0\ndisplay_name: Core\n"
    'platform:\n  os: linux\n  release: "26.04"\n  arch: amd64\n'
    "inputs: []\nsecrets: []\npersistent_paths: []\n"
)
TARGET = AnsibleTarget("203.0.113.10", "vpsmith")


def make_core(data_dir: Path):
    package = data_dir / "releases" / "core-x" / "1.0.0"
    (package / "ansible").mkdir(parents=True)
    (package / "module.yaml").write_text(MODULE, encoding="utf-8")
    (package / "ansible" / "apply.yml").write_text("---\n- name: stub\n", encoding="utf-8")
    (package / "ansible" / "validate.yml").write_text("---\n- name: stub\n", encoding="utf-8")
    (package / "cloud-init.yaml.j2").write_text("#cloud-config\n", encoding="utf-8")
    from vpsmith.platform.manifest import load_package

    return replace(
        load_package(package),
        release_tag="vpsmith/core-x/1.0.0",
        release_commit="a" * 40,
    )


def desired_ref(package_id, version):
    return PackageRef.with_inputs(package_id, version, f"vpsmith/{package_id}/{version}", {})


class CoreAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._age = self.enterContext(fake_age_tools())
        self.package = make_core(self.data_dir)
        save_state(self.data_dir, State(project_name="t"))
        self.set_target(desired=None)

    def set_target(self, desired):
        save_state(
            self.data_dir,
            replace(
                load_state(self.data_dir),
                target=TargetState(host="203.0.113.10", bootstrap_complete=True, core=None, desired_core=desired),
            ),
        )

    def run_apply(self):
        context = OperationContext(
            self.data_dir,
            TARGET,
            execute=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
        return run_operation(context, self.package, "apply", {})

    def test_rebuild_adoption_allows_first_core_apply_without_desired(self):
        self.assertEqual(self.run_apply().status, "success")

    def test_desired_mismatch_still_blocks_first_apply(self):
        self.set_target(desired=desired_ref("other-core", "9.9.9"))
        with self.assertRaises(RunnerError):
            self.run_apply()

    def test_matching_desired_still_allowed(self):
        self.set_target(desired=desired_ref("core-x", "1.0.0"))
        self.assertEqual(self.run_apply().status, "success")


if __name__ == "__main__":
    unittest.main()
