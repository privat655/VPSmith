"""Write the compatibility fixture of the checked-out VPSmith version: PYTHONPATH=src python3 <this> <version>.

Run it once per production version whose formats differ from all earlier fixtures, from the clean
release checkout, and commit the directory it writes. tests/integration/test_compatibility.py then
proves that every later Studio still reads it. Real age, git, tar, zstd and ssh-keygen do the work;
only Ansible is recorded, so no target is needed. The project is synthetic, never a real one.
"""

import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import yaml

from vpsmith.platform.ansible import AnsibleTarget
from vpsmith.platform.bootstrap import ensure_ssh_keypair
from vpsmith.platform.containers import ContainerStore
from vpsmith.platform.gitsync import GitRepo, commit_changes, initialize_repository
from vpsmith.platform.model import GitSource, PackageRef, TargetState
from vpsmith.platform.releases import ReleaseSource, create_release, release_catalog
from vpsmith.platform.runner import OperationContext, run_operation
from vpsmith.platform.secrets import ensure_local_age_identity, generate_missing_secrets, merge_secret_values
from vpsmith.platform.state import load_state, save_state
from vpsmith.platform.tools import run
from vpsmith.platform.workspace import Workspace

PASSWORD = "vpsmith compatibility fixture"
PROJECT = "compat"
TARGET = AnsibleTarget("203.0.113.30", "vpsmith", 22)
PLAY = "---\n- name: recorded\n  hosts: all\n  gather_facts: false\n  tasks: []\n"
CORE = {
    "schema": 1,
    "id": "core-compat",
    "kind": "core",
    "version": "1.0.0",
    "display_name": "Compatibility Core",
    "platform": {"os": "ubuntu", "release": "26.04", "arch": "amd64"},
    "inputs": [
        {"id": "domain", "type": "string", "required": True, "label": "Domain"},
        {"id": "workers", "type": "integer", "required": False, "default": 2},
        {"id": "public", "type": "boolean", "required": False, "default": True},
        {"id": "tls_mode", "type": "choice", "required": False, "default": "public", "choices": ["public", "internal"]},
    ],
    "secrets": [
        {"id": "admin_password", "source": "user", "label": "Admin password"},
        {"id": "session_key", "source": "generated"},
    ],
    "persistent_paths": ["/srv/vpsmith/core-compat/data"],
}
APP = {
    "schema": 1,
    "id": "app-compat",
    "kind": "app",
    "version": "1.0.0",
    "display_name": "Compatibility App",
    "core": "core-compat",
    "requires": [],
    "inputs": [],
    "secrets": [{"id": "app_key", "source": "generated"}],
    "persistent_paths": ["/var/lib/app-compat"],
    "backup_artifact_paths": ["/var/lib/app-compat/exports"],
}
CORE_INPUTS = {"domain": "compat.test", "workers": 3, "public": False, "tls_mode": "internal"}


def write_package(repo: Path, manifest: dict, playbooks: tuple[str, ...]) -> None:
    package = repo / "packages" / manifest["id"]
    (package / "ansible").mkdir(parents=True)
    (package / "module.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    for name in playbooks:
        (package / "ansible" / f"{name}.yml").write_text(PLAY, encoding="utf-8")
    if manifest["kind"] == "core":
        (package / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")


def recorded(argv, **kwargs):
    """ansible-playbook succeeds without a target; backup.yml delivers a storage archive. Tools run for real."""
    if Path(argv[0]).name != "ansible-playbook":
        return run(argv, **kwargs)
    values = {}
    for argument in argv:
        if str(argument).startswith("@"):
            values.update(yaml.safe_load(Path(argument[1:]).read_text().replace("!unsafe ", "")))
    if Path(argv[-1]).name == "backup.yml":
        with tempfile.TemporaryDirectory() as root:
            data = Path(root) / "srv/vpsmith/core-compat/data"
            data.mkdir(parents=True)
            (data / "state.db").write_text("persistent data of core-compat\n")
            archive = values["vpsmith_archive_local"]
            subprocess.run(["tar", "--zstd", "-C", root, "-cf", archive, "srv/vpsmith/core-compat/data"], check=True)
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def generate(destination: Path) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        store = ContainerStore(Path(temporary) / "data")
        opened = store.create(PROJECT, PASSWORD)
        ensure_local_age_identity(opened.path)
        ensure_ssh_keypair(opened.path)
        repo = initialize_repository(opened.path)
        save_state(opened.path, replace(load_state(opened.path), source=GitSource(kind="local")))
        write_package(repo, CORE, ("apply", "validate", "stop", "start"))
        write_package(repo, APP, ("apply", "validate", "remove", "backup", "export-secrets"))
        commit_changes(GitRepo(repo, None), "Add compatibility packages\n", push=False)
        _core, core_tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-compat")
        _app, app_tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "app-compat")
        merge_secret_values(opened.path, "core-compat", {"admin_password": "compat admin password"})
        generate_missing_secrets(opened.path, "core-compat", ("session_key",))
        generate_missing_secrets(opened.path, "app-compat", ("app_key",))
        core_ref = PackageRef.with_inputs("core-compat", "1.0.0", core_tag, CORE_INPUTS)
        target = TargetState(TARGET.host, bootstrap_complete=True, core=core_ref)
        target = replace(target, apps=(PackageRef("app-compat", "1.0.0", app_tag),))
        save_state(opened.path, replace(load_state(opened.path), target=target))
        workspace = Workspace(opened.path, opened.backups)
        core = workspace.release("core-compat", "1.0.0", core_tag)
        run_operation(OperationContext(opened.path, TARGET, execute=recorded), core, "validate", CORE_INPUTS)
        backups = workspace.backups()
        backups.tools = replace(
            backups.tools,
            execute=recorded,
            operation_runner=lambda context, *args: run_operation(replace(context, execute=recorded), *args),
        )
        snapshot = backups.create(core, inputs=CORE_INPUTS)

        destination.mkdir(parents=True)
        with store.export_config_backup() as exported:
            (destination / "project-B2.vpsmith.age").write_bytes(exported.read())
        (destination / "internal").mkdir()
        (destination / "internal" / snapshot.name).write_bytes(snapshot.read_bytes())
        expected = {
            "project": PROJECT,
            "state": load_state(opened.path).to_dict(),
            "releases": release_catalog(repo),
            "secrets": ["admin_password", "app_key", "session_key"],
            "history": len((opened.path / "history" / "operations.jsonl").read_text().splitlines()),
            "snapshot": snapshot.name,
        }
        (destination / "expected.json").write_text(json.dumps(expected, indent=1, sort_keys=True) + "\n")
        store.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    generate(Path(__file__).resolve().parent / sys.argv[1])
