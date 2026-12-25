import os
import shutil
import subprocess
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "packages-examples"
PLAYBOOKS = sorted(path for path in EXAMPLES.rglob("ansible/*.yml") if path.name != "vars.yml")


@pytest.mark.parametrize("playbook", PLAYBOOKS, ids=lambda path: str(path.relative_to(EXAMPLES)))
def test_example_playbook_passes_the_controller_syntax_check(playbook, tmp_path):
    # Module names resolve at parse time, so this also proves every module exists in the pinned collections.
    assert shutil.which("ansible-playbook"), "integration test requires ansible-playbook"
    config = tmp_path / "ansible.cfg"
    config.write_text("", encoding="utf-8")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("ANSIBLE_")}
    for name in ("ANSIBLE_COLLECTIONS_PATH", "ANSIBLE_HOME"):
        if name in os.environ:
            environment[name] = os.environ[name]
    result = subprocess.run(
        ["ansible-playbook", "-i", "managed,", "--syntax-check", str(playbook)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**environment, "ANSIBLE_CONFIG": str(config), "ANSIBLE_LOCAL_TEMP": str(tmp_path)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
