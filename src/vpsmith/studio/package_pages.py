"""The parts of the package pages: the page of one package and its edit page."""

from dataclasses import dataclass
from pathlib import Path

from flask import request
from werkzeug.exceptions import HTTPException

from vpsmith.platform.gitsync import GitRepo, GitStatus, GitSyncError, tag_dates
from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import InvalidPackage, ModulePackage, PackageError
from vpsmith.platform.model import TargetState
from vpsmith.platform.overview import adopting
from vpsmith.platform.workspace import PackageStatus, Workspace

from .common import secret_rows
from .overview_page import PackageRow
from .package_files import checked_package, editable_path
from .storage_page import place_names


def shown_package(ws: Workspace, root: Path, package_id: str) -> tuple[ModulePackage | None, InvalidPackage | None]:
    """The package that the page shows, and the error of the package in the repository.

    If the package in the repository has an error, the page shows the installed release, which the user can operate.
    If there is no installed release or Studio cannot read it, the page shows only the error.
    """
    package, broken = checked_package(root, package_id)
    if broken is None:
        return package, None
    ref = ws.installed_ref(package_id)
    if ref is None:
        return None, broken
    try:
        return ws.observe(ref.id, ref.version, ref.release_tag), broken
    except (PackageError, GitSyncError):
        return None, broken


def package_view(ws: Workspace, package: ModulePackage, broken: InvalidPackage | None, git: GitStatus | None) -> dict:
    """The values of the page of a package. `git` is the local Git status, or None if Studio cannot read it."""
    package_id, state = package.id, ws.state
    context = ws.status_context(git, read_history(ws.path))
    status = ws.package_status(package, context, request.args.get("version"))
    dates = tag_dates(GitRepo(ws.repo, ws.token), f"vpsmith/{package_id}/*")
    installed = status.installed
    playbooks = _playbooks(installed)
    previous = status.previous
    return {
        "broken": broken,
        "package": package,
        "package_id": package_id,
        "remote": ws.remote,
        "row": PackageRow(package_id, package.display_name, package.kind, status.ref, status),
        "status": status,
        "ref": status.ref,
        "releases": status.releases,
        "release_rows": _release_rows(status.releases, dates),
        # There are up to three apply forms: the offered release or draft, "Konfiguration ändern" and the way back.
        "offer": _offer(package, status),
        "adopting": adopting(state, package_id),
        "configure_secrets": secret_rows(installed) if installed and status.ref else [],
        "previous": previous,
        "previous_secrets": secret_rows(previous) if previous else [],
        "installed_package": installed,
        "desired_version": _desired_version(state.target, package_id),
        "optional_ops": [op for op in ("restart", "stop", "start") if op in playbooks],
        "has_logs": "logs" in playbooks,
        "has_backup": "backup" in playbooks,
        "has_export": "export-secrets" in playbooks,
        "export_package": status.export,
        "snapshots": _package_snapshots(ws, package_id),
        "places": place_names(state.storage),
        "file_count": sum(1 for path in package.path.rglob("*") if path.is_file()),
    }


def _offer(package: ModulePackage, status: PackageStatus) -> dict | None:
    """The form for the install that the page offers: of the draft, or of the newest release."""
    if status.draft_inputs is not None:
        offered, values, action = package, status.draft_inputs, f"/project/release/{package.id}/plan"
    elif status.install is not None:
        offered, values, _kind = status.install
        action = f"/target/{package.id}/plan/apply"
    else:
        return None
    return {"package": offered, "values": values, "secrets": secret_rows(offered), "action": action}


def _package_snapshots(ws: Workspace, package_id: str) -> list:
    entries = ws.backups(with_target=False).snapshots()
    return [entry for entry in entries if entry.info and entry.info.package_id == package_id]


def _release_rows(releases: tuple, dates: dict) -> list[tuple]:
    """For each release, newest first: the version, the tag, the date of the tag and the version before it."""
    return [
        (version, tag, dates.get(tag, ""), releases[index - 1][0] if index else "")
        for index, (version, tag) in reversed(list(enumerate(releases)))
    ]


def _playbooks(installed: ModulePackage | None) -> set[str]:
    return set() if installed is None else {path.stem for path in (installed.path / "ansible").glob("*.yml")}


def _desired_version(target: TargetState | None, package_id: str) -> str | None:
    """The version of the Core that the Cloud-init of the target comes from, if the package is this Core."""
    desired = None if target is None else target.desired_core
    return None if desired is None or desired.id != package_id else desired.version


def file_list(root: Path) -> tuple[str, ...]:
    return tuple(sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()))


def file_tree(root: Path, files: tuple[str, ...], required: tuple[str, ...]) -> tuple[dict, ...]:
    """The files of a package as a tree of folders for the edit page."""
    branches = {}
    for relative in files:
        *folders, name = relative.split("/")
        branch = branches
        for folder in folders:
            branch = branch.setdefault(folder, {})
        branch[name] = relative
    return _FileTree(root, required).nodes(branches)


@dataclass(frozen=True)
class _FileTree:
    root: Path
    required: tuple[str, ...]

    def nodes(self, branch: dict) -> tuple[dict, ...]:
        """The nodes of a folder: first its folders, then its files, each by name."""
        entries = sorted(branch.items(), key=lambda item: (isinstance(item[1], str), item[0]))
        return tuple(self._node(name, value) for name, value in entries)

    def _node(self, name: str, value: dict | str) -> dict:
        if isinstance(value, dict):
            return {"name": name, "path": None, "children": self.nodes(value)}
        editable, required = self._editable(value), value in self.required
        return {"name": name, "path": value, "children": None, "editable": editable, "required": required}

    def _editable(self, relative: str) -> bool:
        try:
            editable_path(self.root, relative)
        except HTTPException:
            return False
        return True


def selected_file(root: Path, files: tuple[str, ...]) -> tuple[str | None, str | None]:
    """The file that the editor opens and its content: the file of the request, else `module.yaml` or the first file."""
    selected = request.args.get("file", "") or ("module.yaml" if "module.yaml" in files else files[0] if files else "")
    if selected not in files:
        return None, None
    try:
        content = editable_path(root, selected).read_text(encoding="utf-8")
    except HTTPException:
        return None, None
    return selected, content
