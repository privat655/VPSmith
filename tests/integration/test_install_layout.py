import os
import shutil
import subprocess
import venv
from pathlib import Path


def test_controller_editable_install_finds_and_runs_resources(tmp_path):
    source = Path(__file__).resolve().parents[2]
    app = tmp_path / "app"
    app.mkdir()
    for directory in ("src", "automation", "packages-examples"):
        shutil.copytree(source / directory, app / directory, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(source / "pyproject.toml", app)
    # The station installs editably, in this layout, with the controller extra and the exact pins.
    assert '-c "$dir/constraints.txt" -e "$dir[station]"' in (source / "deploy" / "vpsmith").read_text()
    environment = tmp_path / "venv"
    venv.EnvBuilder(with_pip=True, system_site_packages=True).create(environment)
    python = str(environment / "bin/python")
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    subprocess.run(
        [python, "-m", "pip", "install", "--no-build-isolation", "-e", str(app)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    probe = """
import subprocess, sys
from pathlib import Path
from vpsmith.platform import ansible
from vpsmith.studio import create_app
root = Path(sys.argv[1])
assert Path(ansible.__file__).is_relative_to(root / "src")
app = create_app(Path(sys.argv[2]), {"TESTING": True})
assert app.config["VPSMITH_EXAMPLES_DIR"] == root / "packages-examples"
assert list(app.config["VPSMITH_EXAMPLES_DIR"].iterdir())
seen = []
def execute(argv, **kwargs):
    playbook = Path(argv[-1])
    assert playbook.is_file(), playbook
    seen.append(playbook.name)
    return subprocess.CompletedProcess(argv, 0)
context = ansible.PlaybookContext(Path(sys.argv[2]), ansible.AnsibleTarget("127.0.0.1", "test"), execute=execute)
for path in (root / "automation").glob("*.yml"):
    ansible.run_automation(context, path.name, {})
assert len(seen) >= 7
subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", "-e",
                "ansible_python_interpreter=" + sys.executable, str(root / "automation/test-connection.yml")], check=True)
"""
    result = subprocess.run(
        [python, "-c", probe, str(app), str(tmp_path / "data")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
