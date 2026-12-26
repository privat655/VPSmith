"""The files of a package in the repository of the project: the paths that a request names, and a new package."""

import re
from pathlib import Path

from flask import abort

from vpsmith.platform.manifest import (
    SEGMENT,
    InvalidPackage,
    ModulePackage,
    PackageError,
    load_package,
)

from .common import workspace

TEXT_SUFFIXES = {".yml", ".yaml", ".j2", ".json", ".txt", ".container", ".network", ".service", ".md"}
FILE_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
UNSAFE_PARTS = frozenset({"", ".", ".."})
STUB_PLAYBOOK = (
    "---\n- name: {action} {pid}\n  hosts: all\n  gather_facts: false\n  become: true\n"
    "  tasks:\n    - name: Placeholder: implement {action} for {pid}\n"
    '      ansible.builtin.debug:\n        msg: "Implement {action} for {pid}."\n'
)
# For each `kind` of package: the lines of `module.yaml` that only packages of this `kind` have, and the playbooks.
SCAFFOLDS = {
    "core": ("platform:\n  os: TODO-os\n  release: TODO-release\n  arch: TODO-arch\n", ("apply", "validate")),
    "app": ("core: TODO-core-id\nrequires: []\n", ("apply", "validate", "remove")),
}


def package_root(package_id: str, *, allow_missing: bool = False) -> Path:
    """The folder of a package in the folder `packages` of the repository. It is not a symbolic link."""
    packages = (workspace().require_repository() / "packages").resolve()
    candidate = packages / package_id
    if not SEGMENT.fullmatch(package_id) or candidate.is_symlink():
        abort(404, "package not found")
    root = candidate.resolve()
    missing_not_allowed = not root.is_dir() and not allow_missing
    if missing_not_allowed or root.parent != packages:
        abort(404, "package not found")
    return root


def contained_file(root: Path, relative: str) -> Path:
    """The path of a file in the package. No part of the path is a symbolic link."""
    parts = relative.split("/")
    if not FILE_PATH.fullmatch(relative) or not UNSAFE_PARTS.isdisjoint(parts):
        abort(400, "invalid file path")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            abort(400, "symbolic links cannot be edited in Studio")
    try:
        path.resolve(strict=False).relative_to(root)
    except ValueError:
        abort(400, "file path escapes package")
    return path


def editable_path(root: Path, relative: str) -> Path:
    """The path of a text file of the package that the editor can open."""
    path = contained_file(root, relative)
    regular = path.is_file() and not path.is_symlink()
    if not regular or path.suffix not in TEXT_SUFFIXES:
        abort(404, "editable package file not found")
    return path


def working_package(root: Path, package_id: str) -> ModulePackage:
    package = load_package(root)
    if package.id != package_id:
        raise PackageError("package id must match its directory name")
    return package


def checked_package(root: Path, package_id: str) -> tuple[ModulePackage | None, InvalidPackage | None]:
    """The package in the repository, or None and the error if the package has an error."""
    try:
        return working_package(root, package_id), None
    except (PackageError, OSError) as exc:
        return None, InvalidPackage(package_id, str(exc))


def write_scaffold(root: Path, package_id: str, kind: str) -> None:
    """Write the necessary files of a new package. Its `module.yaml` and its playbooks have placeholders."""
    fields, playbooks = SCAFFOLDS[kind]
    (root / "ansible").mkdir(parents=True)
    (root / "module.yaml").write_text(
        f"schema: 1\nid: {package_id}\nkind: {kind}\nversion: 0.1.0\ndisplay_name: {package_id}\n{fields}"
        "inputs: []\nsecrets: []\npersistent_paths: []\n",
        encoding="utf-8",
    )
    for name in playbooks:
        (root / "ansible" / f"{name}.yml").write_text(
            STUB_PLAYBOOK.format(action=name, pid=package_id), encoding="utf-8"
        )
    if kind == "core":
        (root / "cloud-init.yaml.j2").write_text("#cloud-config\n", encoding="utf-8")
