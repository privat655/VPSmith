"""Immutable Studio release tags: catalog, creation and verified materialization."""

import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

import yaml

from .files import write_durably
from .gitsync import (
    GitRepo,
    archive_commit,
    commit_changes,
    commit_release,
    create_tag,
    head_commit,
    list_remote_tags,
    list_tags,
    release_worktree,
    resolve_local_tag,
    resolve_remote_tag,
    tag_commits,
    verify_tree,
)
from .manifest import SEGMENT, ModulePackage, PackageError, check_persistent_overlaps, load_package, segment
from .tools import run

RELEASE_CATALOG = "release-catalog.json"
RELEASE_METADATA = ".vpsmith-release.json"
SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")


@dataclass(frozen=True)
class ReleaseSource:
    """The project repository and the authority for its release tags.

    In GitHub mode (`remote`), the tags on `origin` are the authority. In Local Git, the local tags are the authority.
    """

    git_repo: GitRepo
    remote: bool


@dataclass(frozen=True)
class ReleaseRef:
    """A package version and its release tag, before `materialize_release` makes sure that they are correct."""

    package_id: str
    version: str
    tag: str

    def matches(self, package: ModulePackage) -> bool:
        return (package.id, package.version) == (self.package_id, self.version)


@dataclass(frozen=True)
class _Authority:
    """Where Studio gets the commit of a release tag, and where it keeps the release files."""

    folder: str
    resolve: Callable[[GitRepo, str], str]
    display_only: bool = False


_AUTHORITIES = {
    "github": _Authority("releases", resolve_remote_tag),
    "local": _Authority("releases", resolve_local_tag),
    "observation": _Authority("release-observations", resolve_local_tag, display_only=True),
}


def release_tag(package_id: str, version: str) -> str:
    return f"vpsmith/{package_id}/{version}"


def release_catalog(repo: Path) -> dict[str, str]:
    """Tags Studio created or the administrator adopted on connect, bound to their commit."""
    path = Path(repo).parent / RELEASE_CATALOG
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError("release catalog is invalid") from exc
    # The keys of a JSON object are always strings.
    if not isinstance(raw, dict) or not all(isinstance(commit, str) for commit in raw.values()):
        raise PackageError("release catalog is invalid")
    return raw


def _write_catalog(repo: Path, catalog: dict[str, str]) -> None:
    write_durably(Path(repo).parent / RELEASE_CATALOG, (json.dumps(catalog, sort_keys=True, indent=1) + "\n").encode())


def adopt_repository_releases(repo: Path, token: str | None, *, execute=run, replace_all: bool = False) -> None:
    """Explicit connect/reconnect trust: adopt the release tags that exist right now."""
    tags = tag_commits(GitRepo(Path(repo), token, execute), "vpsmith/")
    _write_catalog(repo, tags if replace_all else {**release_catalog(repo), **tags})


def list_releases(source: ReleaseSource, package_id: str, *, observed: bool = False) -> tuple[tuple[str, str], ...]:
    """The releases of a package that the release catalog trusts, as (version, tag) in version order.

    An observation reads the local tags, also in GitHub mode.
    """
    tagged = _release_tags(replace(source, remote=False) if observed else source, package_id)
    catalog = release_catalog(source.git_repo.path)
    return tuple((version, tag) for version, tag in tagged if tag in catalog)


def create_release(
    source: ReleaseSource, package_id: str, *, expected_commit: str | None = None, release_version: str | None = None
) -> tuple[ModulePackage, str]:
    """Make the next release of a package. Give the released package and its tag.

    The commit and the version of a release plan must not change before the release.
    """
    git_repo = source.git_repo
    package = _releasable_package(git_repo.path, package_id)
    current_commit = head_commit(git_repo)
    if expected_commit is not None and current_commit != expected_commit:
        raise PackageError("project repository changed since the release plan")
    version = _planned_version(package.version, _tagged_versions(source, package.id))
    if release_version is not None and version != release_version:
        raise PackageError("release version changed since the release plan")
    message = f"Release {package.id} {version}\n"
    if expected_commit is None:
        current_commit = commit_changes(git_repo, message, push=False)
    with release_worktree(git_repo, current_commit, push=source.remote) as work:
        if version != package.version:
            _write_version(work / "packages" / package.id / "module.yaml", version)
        commit = commit_release(replace(git_repo, path=work), message)
        package = replace(load_package(work / "packages" / package.id), path=package.path)
    return _tag_release(source, package, commit)


def planned_release_version(source: ReleaseSource, package_id: str) -> str:
    """The version that `create_release` gives the next release of a package."""
    package = load_package(source.git_repo.path / "packages" / package_id)
    return _planned_version(package.version, _tagged_versions(source, package_id))


def materialize_release(project_dir: Path, git_repo: GitRepo, release: ReleaseRef, *, authority: str) -> ModulePackage:
    """The files of a release below `project_dir`, from the commit that the authority gives for the tag.

    The release catalog must bind the tag to the same commit.
    """
    _check_release(release, authority)
    rules = _AUTHORITIES[authority]
    destination = Path(project_dir) / rules.folder / release.package_id / release.version
    commit = rules.resolve(git_repo, release.tag)
    if release_catalog(git_repo.path).get(release.tag) != commit:
        raise PackageError(f"release tag was not created by Studio or adopted on connect: {release.tag}")
    fields = {"release_tag": release.tag, "release_commit": commit}
    if destination.is_dir():
        cached = _cached_release(destination, release, fields, rules)
        if cached is not None:
            return cached
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vpsmith-release-", dir=project_dir) as temporary:
        _install(_extract_release(git_repo, release, commit, Path(temporary)), destination, fields)
    return replace(load_package(destination), **fields)


def _release_tags(source: ReleaseSource, package_id: str) -> tuple[tuple[str, str], ...]:
    """Each release tag of a package as (version, tag) in version order. The release catalog can trust a tag or not."""
    segment(package_id, "package id")
    prefix = f"vpsmith/{package_id}/"
    tags = (
        list_remote_tags(source.git_repo, f"refs/tags/{prefix}*")
        if source.remote
        else list_tags(source.git_repo, f"{prefix}*")
    )
    # The pattern also finds tags such as `vpsmith/<id>/a/b`. Studio does not make these tags, and they cause no error.
    versions = ((tag.removeprefix(prefix), tag) for tag in tags if tag.startswith(prefix))
    releases = [(version, tag) for version, tag in versions if SEGMENT.fullmatch(version)]
    return tuple(sorted(releases, key=lambda item: version_key(item[0])))


def _tagged_versions(source: ReleaseSource, package_id: str) -> set[str]:
    """The versions of all release tags of a package, also of the tags that the release catalog does not trust."""
    return {version for version, _tag in _release_tags(source, package_id)}


def _releasable_package(repo: Path, package_id: str) -> ModulePackage:
    package_id = segment(package_id, "package id")
    package_path = repo / "packages" / package_id
    package = load_package(package_path)
    if package_path.is_symlink() or package.id != package_id:
        raise PackageError("package id must match its directory name")
    check_persistent_overlaps(package, repo / "packages")
    return package


def _tag_release(source: ReleaseSource, package: ModulePackage, commit: str) -> tuple[ModulePackage, str]:
    """Make the release tag of `commit`. Add the tag to the release catalog with the commit that the authority gives."""
    git_repo = source.git_repo
    tag = release_tag(package.id, package.version)
    create_tag(git_repo, tag, push=source.remote, commit=commit)
    commit = resolve_remote_tag(git_repo, tag) if source.remote else resolve_local_tag(git_repo, tag)
    _write_catalog(git_repo.path, {**release_catalog(git_repo.path), tag: commit})
    return replace(package, release_tag=tag, release_commit=commit), tag


def _check_release(release: ReleaseRef, authority: str) -> None:
    segment(release.package_id, "package id")
    segment(release.version, "package version")
    if authority not in _AUTHORITIES:
        raise PackageError(f"unsupported release authority: {authority}")
    expected_tag = release_tag(release.package_id, release.version)
    if release.tag != expected_tag:
        raise PackageError(f"release tag must be {expected_tag}")


def _cached_release(
    destination: Path, release: ReleaseRef, fields: dict[str, str], rules: _Authority
) -> ModulePackage | None:
    """The release from the files of an earlier call, if a display can use them.

    Execution always makes the files again from the Git tag. It does not trust the files of an earlier call.
    For execution, raise `PackageError` if the tag now has a different commit than in these files.
    """
    try:
        metadata = json.loads((destination / RELEASE_METADATA).read_text(encoding="utf-8"))
        package = load_package(destination)
    except (OSError, json.JSONDecodeError, PackageError):
        metadata = package = None
    if rules.display_only:
        return replace(package, **fields) if metadata == fields and release.matches(package) else None
    if _tag_moved(metadata, fields):
        raise PackageError(f"released Git tag changed after creation: {release.tag}")
    return None


def _tag_moved(metadata: object, fields: dict[str, str]) -> bool:
    return (
        isinstance(metadata, dict)
        and metadata.get("release_tag") == fields["release_tag"]
        and metadata.get("release_commit") != fields["release_commit"]
    )


def _extract_release(git_repo: GitRepo, release: ReleaseRef, commit: str, folder: Path) -> Path:
    """Extract the package files of `commit` into `folder`. Give the package folder after all checks."""
    root = f"packages/{release.package_id}"
    archive, extracted = folder / "release.tar", folder / "contents"
    extracted.mkdir()
    archive_commit(git_repo, commit, root, archive)
    _extract_archive(archive, PurePosixPath(root), extracted)
    source = extracted / root
    if not release.matches(load_package(source)):
        raise PackageError("Git release tag does not match its package manifest")
    verify_tree(git_repo, commit, root, extracted)
    return source


def _extract_archive(archive: Path, root: PurePosixPath, destination: Path) -> None:
    try:
        with tarfile.open(archive, "r:") as opened:
            members = opened.getmembers()
            for member in members:
                _validate_archive_member(member, root)
            opened.extractall(destination, members=members, filter="data")
    except (OSError, tarfile.TarError) as exc:
        raise PackageError("Git release archive is invalid") from exc


def _install(source: Path, destination: Path, fields: dict[str, str]) -> None:
    """Copy the release files and their metadata. Move the copy to `destination` in one step."""
    staged = destination.parent / f".{destination.name}.new"
    shutil.rmtree(staged, ignore_errors=True)
    shutil.copytree(source, staged, symlinks=True)
    (staged / RELEASE_METADATA).write_text(json.dumps(fields, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(staged, destination)


def _next_patch(version: str, existing: set[str]) -> str:
    match = SEMVER.fullmatch(version)
    if match is None:
        raise PackageError("Studio-managed versions must use MAJOR.MINOR.PATCH")
    major, minor, patch = (int(part) for part in match.groups())
    while True:
        patch += 1
        candidate = f"{major}.{minor}.{patch}"
        if candidate not in existing:
            return candidate


def _planned_version(version: str, existing: set[str]) -> str:
    versions = (version, *existing)
    if existing and all(SEMVER.fullmatch(item) for item in versions):
        latest = max(existing, key=version_key)
        if version_key(version) <= version_key(latest):
            return _next_patch(latest, existing)
    return _next_patch(version, existing) if version in existing else version


def _write_version(manifest_path: Path, version: str) -> None:
    try:
        content = manifest_path.read_bytes().decode("utf-8")
        root = yaml.compose(content, Loader=yaml.SafeLoader)
        values = (
            [value for key, value in root.value if key.value == "version"] if isinstance(root, yaml.MappingNode) else []
        )
        if len(values) != 1 or not isinstance(values[0], yaml.ScalarNode):
            raise PackageError("module.yaml has no unique top-level version field")
        scalar = values[0]
        ending = "\r\n" if content[scalar.start_mark.index : scalar.end_mark.index].endswith("\r\n") else "\n"
        replacement = version + (ending if scalar.style in {"|", ">"} else "")
        manifest_path.write_bytes(
            (content[: scalar.start_mark.index] + replacement + content[scalar.end_mark.index :]).encode("utf-8")
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise PackageError("could not update Studio-managed package version") from exc


def _validate_archive_member(member: tarfile.TarInfo, root: PurePosixPath) -> None:
    if not _safe_path(member, root):
        raise PackageError("Git release archive contains an unsafe path")
    link = member.issym() or member.islnk()
    supported = link or member.isfile() or member.isdir()
    if not supported:
        raise PackageError("Git release archive contains an unsupported file type")
    if link and PurePosixPath(member.linkname).is_absolute():
        raise PackageError("Git release archive contains an unsafe link")


def _safe_path(member: tarfile.TarInfo, root: PurePosixPath) -> bool:
    """True if a member is in `root` or is a folder above it. A path with `..` or an absolute path is not safe."""
    path = PurePosixPath(member.name)
    if path.is_absolute() or ".." in path.parts:
        return False
    inside = path == root or root in path.parents
    return inside or (member.isdir() and path in root.parents)


def version_key(version: str) -> tuple:
    match = SEMVER.fullmatch(version)
    if match:
        return (0, *(int(part) for part in match.groups()))
    return (1, version)
