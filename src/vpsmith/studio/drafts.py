"""The draft of a package: its state in the repository, which Studio can make the next version of the package."""

from dataclasses import dataclass, replace

from flask import abort

from vpsmith.platform.gitsync import GitRepo, changed_files, fetch_status, head_commit, local_status
from vpsmith.platform.history import record_action
from vpsmith.platform.manifest import ModulePackage
from vpsmith.platform.releases import (
    ReleaseSource,
    create_release,
    list_releases,
    planned_release_version,
    release_tag,
)
from vpsmith.platform.workspace import Workspace

from .package_files import package_root, working_package


@dataclass(frozen=True)
class Draft:
    package: ModulePackage  # with the version and the tag of the next release
    commit: str
    previous: str | None  # the newest version, None before the first one
    previous_tag: str | None
    changed: int  # the number of files that differ from the newest version

    def payload(self) -> dict:
        """The values of a signed plan that makes the version."""
        return {"package_id": self.package.id, "version": self.package.version, "commit": self.commit}


def read_draft(ws: Workspace, package_id: str) -> Draft | None:
    """The draft, or None without a change since the newest version. GitHub must have the same state."""
    repo = GitRepo(ws.require_repository(), ws.token)
    working_package(package_root(package_id), package_id)
    status = fetch_status(repo) if ws.remote else local_status(repo, remote=False)
    if not status.in_sync:
        abort(409, "Save and sync all changes first.")
    source = ReleaseSource(repo, ws.remote)
    releases = list_releases(source, package_id)
    previous, previous_tag = releases[-1] if releases else (None, None)
    changed = changed_files(repo, f"packages/{package_id}", base_ref=previous_tag or "")
    if not changed:
        return None
    package = draft_package(package_id, planned_release_version(source, package_id))
    return Draft(package, head_commit(repo), previous, previous_tag, len(changed))


def draft_package(package_id: str, version: str) -> ModulePackage:
    """The package in the repository as `version`, before Studio makes this version."""
    package = working_package(package_root(package_id), package_id)
    return replace(package, version=version, release_tag=release_tag(package_id, version))


def make_version(ws: Workspace, package_id: str, *, version: str | None = None, commit: str | None = None):
    """Make the next version of the package. A plan gives the `version` and the `commit`, which must not change."""
    repo = GitRepo(ws.require_repository(), ws.token)
    if commit is not None and local_status(repo, remote=ws.remote).dirty:
        abort(409, "The repository changed since the review. Review it again.")
    source = ReleaseSource(repo, ws.remote)
    package, tag = create_release(source, package_id, expected_commit=commit, release_version=version)
    released = ws.release(package.id, package.version, tag)
    text = f"Version {tag} on commit {package.release_commit}.\n"
    record_action(ws.path, "release", text, package=(package.id, package.version))
    return released
