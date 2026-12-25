"""The release gate runs on the controller stack a station installs (constraints.txt, requirements.yml)."""

import json
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def installed(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def test_the_gate_runs_on_the_pinned_controller_stack():
    lines = (ROOT / "constraints.txt").read_text().splitlines()
    pins = dict(line.split("==") for line in lines if line and not line.startswith("#"))
    differing = {name: (pin, installed(name)) for name, pin in pins.items() if installed(name) != pin}
    assert not differing, f"not the station's stack (pinned, installed): {differing}; run make setup"
    assert shutil.which("ansible-playbook"), "ansible-playbook is missing; run make setup"
    version = subprocess.run(["ansible-playbook", "--version"], capture_output=True, text=True, check=True).stdout
    assert f"[core {pins['ansible-core']}]" in version.splitlines()[0], "ansible-playbook on PATH is another install"
    [pin] = yaml.safe_load((ROOT / "requirements.yml").read_text())["collections"]
    listed = subprocess.run(
        ["ansible-galaxy", "collection", "list", pin["name"], "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
    )
    # The first collection path wins when Ansible resolves the collection.
    found = [entry[pin["name"]]["version"] for entry in json.loads(listed.stdout).values() if pin["name"] in entry]
    assert found[:1] == [pin["version"]], f"{pin['name']} {found} instead of {pin['version']}; run make setup"
