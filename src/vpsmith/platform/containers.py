"""Encrypted project containers on disk: ``<data>/projects/<name>.vpsmith.age``.

``ContainerStore`` creates, opens (decrypts into ``<data>/open/<name>/``), persists, closes,
exports and imports containers, and owns the project password and the data-directory lock.
It knows nothing about Git, packages or the target; that is ``workspace.Workspace``.
"""

import fcntl
import hmac
import os
import posixpath
import re
import shlex
import shutil
import tarfile
import tempfile
import threading
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .files import replace_durably
from .gitsync import GitRepo, GitSyncError, discard_release_leftovers, github_url
from .history import close_interrupted
from .migrations import FormatError, migrate_project
from .model import State
from .state import StateError, load_state, save_state
from .tools import ProcessOptions, run

PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROJECT_SUFFIX = ".vpsmith.age"
# Every temporary file or directory Studio creates in the data directory or an open workspace.
SCRATCH_PREFIX = "vpsmith-"
PASSWORD_MIN_LENGTH = 12
# age reads the passphrase as one terminal line; the kernel holds at most 4095 bytes of it.
PASSWORD_BYTES = 1024
# Exactly the keys that git init/clone and Studio write; anything else could configure commands.
IMPORTED_GIT_CONFIG = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks)"
    r"|user\.(name|email)|remote\.origin\.(url|fetch)|branch\.[^\n]+\.(remote|merge)"
)
# The .git layout git init/clone/commit/fetch/gc produce. Anything else (commondir, gitdir,
# worktrees, modules, config.worktree, info/attributes, objects/info/alternates) redirects
# where Git reads configuration, hooks, attributes or objects.
IMPORTED_GIT_ENTRIES = frozenset(
    {
        "HEAD",
        "ORIG_HEAD",
        "FETCH_HEAD",
        "COMMIT_EDITMSG",
        "config",
        "description",
        "index",
        "packed-refs",
        "hooks",
        "info",
        "logs",
        "objects",
        "refs",
        "branches",
        "gc.log",
    }
)
IMPORTED_GIT_INFO = frozenset({"exclude", "refs"})
IMPORTED_GIT_OBJECT_INFO = frozenset({"packs", "commit-graph", "commit-graphs"})
_DATA_LOCKS: dict[str, int] = {}
_DATA_LOCKS_GUARD = threading.Lock()


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


class ContainerError(RuntimeError):
    """A project container cannot be opened or changed safely."""


@dataclass(frozen=True, slots=True)
class ContainerSummary:
    name: str
    modified_ns: int


@dataclass(frozen=True, slots=True)
class OpenContainer:
    name: str
    path: Path
    session_id: str
    backups: Path  # encrypted VPS-data archives, kept beside (not inside) the container
    migrated_from: int | None = None  # the older format this opening upgraded; sealed in the current one


class ContainerStore:
    """The project containers of one Studio data directory; at most one is open."""

    def __init__(self, data_dir: Path, *, execute=run):
        # Resolved once: every workspace path derives from it, and code that resolves paths must agree.
        self.data_dir = Path(data_dir).resolve()
        self.projects_dir = self.data_dir / "projects"
        self.open_root = self.data_dir / "open"
        self.backups_root = self.data_dir / "backups"
        self.execute = execute
        self._open: OpenContainer | None = None
        self._password: str | None = None
        self._lock = threading.RLock()
        # Gets the open project and its sealed file after an operation and before a close deletes the working copy.
        self.after_seal: Callable[[OpenContainer, Path], None] | None = None
        self._claim_data_dir()

    @property
    def current(self) -> OpenContainer | None:
        return self._open

    @property
    def unsealed(self) -> tuple[str, ...]:
        """Workspaces an earlier Studio process left unsealed; they block projects until resealed or discarded."""
        current = None if self._open is None else self._open.path.name
        return tuple(sorted(path.name for path in self.open_root.iterdir() if path.name != current))

    def request_lock(self):
        return self._lock

    def list_projects(self) -> tuple[ContainerSummary, ...]:
        if not self.projects_dir.is_dir():
            return ()
        projects = []
        for path in self.projects_dir.glob(f"*{PROJECT_SUFFIX}"):
            name = path.name[: -len(PROJECT_SUFFIX)]
            if PROJECT_NAME.fullmatch(name):
                projects.append(ContainerSummary(name=name, modified_ns=path.stat().st_mtime_ns))
        return tuple(sorted(projects, key=lambda item: item.modified_ns, reverse=True))

    def create(self, name: str, password: str) -> OpenContainer:
        with self._lock:
            name = self._validate_name(name)
            self._validate_password(password)
            container = self._container(name)
            if container.exists() or (self.backups_root / name).exists():
                raise ContainerError(f"A project named {name} already exists.")
            self._require_sealed()
            self.close()
            workspace = self.open_root / name
            workspace.mkdir(parents=True, mode=0o700)
            save_state(workspace, State(project_name=name))
            self._open = self._opened(workspace)
            self._password = password
            try:
                self.persist()
            except Exception:
                self._open = None
                self._password = None
                self._delete(workspace, ignore_errors=True)
                shutil.rmtree(self.backups_root / name, ignore_errors=True)
                container.unlink(missing_ok=True)
                raise
            return self._open

    def open(self, name: str, password: str) -> OpenContainer:
        with self._lock:
            name = self._validate_name(name)
            self._validate_password(password)
            container = self._container(name)
            if not container.is_file():
                raise ContainerError(f"Project {name} does not exist.")
            self._require_sealed()
            self.close()
            workspace = self.open_root / name
            migrated = self._extract(container, password, workspace)
            try:
                self._require_project_state(workspace)
            except Exception:
                self._delete(workspace, ignore_errors=True)
                raise
            self._open = self._opened(workspace, migrated)
            self._password = password
            return self._open

    def recover(self, name: str, password: str) -> OpenContainer:
        """Adopt and seal a workspace a failed shutdown left behind; the password must open its container."""
        with self._lock:
            name = self._validate_name(name)
            self._validate_password(password)
            if name not in self.unsealed:
                raise ContainerError(f"Project {name} has no working copy that is not encrypted.")
            container = self._container(name)
            if not container.is_file():
                raise ContainerError(f"There is no project file for {name}; you can only discard it.")
            with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX + "unpack-", dir=self.data_dir) as temporary:
                self._decrypt(container, password, Path(temporary) / "project.tar.zst")
            workspace = self.open_root / name
            migrated = self._migrate(workspace)
            self._require_project_state(workspace)
            self._validate_extracted_links(workspace)
            self._protect_workspace(workspace)
            self.close()
            self._open = self._opened(workspace, migrated)
            self._password = password
            try:
                self._persist(self._open)
            except Exception:
                self._open = None
                self._password = None
                raise
            return self._open

    def discard_unsealed(self, name: str) -> None:
        """Delete an unsealed workspace; its container keeps the state of the last successful seal."""
        with self._lock:
            if name not in self.unsealed:
                raise ContainerError(f"Project {name} has no working copy that is not encrypted.")
            self._delete(self.open_root / name)

    def _opened(self, workspace: Path, migrated_from: int | None = None) -> OpenContainer:
        backups = self.backups_root / workspace.name
        self.backups_root.mkdir(mode=0o700, exist_ok=True)
        backups.mkdir(mode=0o700, exist_ok=True)
        close_interrupted(workspace)  # of a Studio that died during an operation
        return OpenContainer(workspace.name, workspace, uuid.uuid4().hex, backups, migrated_from)

    def persist(self, expected: OpenContainer | None = None) -> Path:
        with self._lock:
            return self._persist(expected)

    def _persist(self, expected: OpenContainer | None = None) -> Path:
        project, password = self._require_open()
        if expected is not None and project != expected:
            raise ContainerError("the open project changed during the operation")
        destination = self._container(project.name)
        self._discard_scratch(project.path)
        self._pack(project.path, password, destination)
        return destination

    def share_sealed(self) -> None:
        """Give the sealed file of the open project to `after_seal`."""
        project, _password = self._require_open()
        if self.after_seal is not None:
            self.after_seal(project, self._container(project.name))

    def change_password(self, current: str, new: str) -> None:
        """Seal the open project with a new password.

        Copies sealed before (exports, ``replaced/``, ``pre-update/``) keep the old one, and every copy holds the
        same age identity, so the safety points stay readable with an old copy and its password.
        """
        with self._lock:
            project, password = self._require_open()
            if not isinstance(current, str) or not hmac.compare_digest(current.encode(), password.encode()):
                raise ContainerError("The current project password is wrong.")
            self._validate_password(new)
            if new == password:
                raise ContainerError("The new project password is the same as the current one.")
            self._password = new
            try:
                self._persist(project)
            except BaseException:
                self._password = password
                raise

    def close(self) -> None:
        with self._lock:
            if self._open is None:
                return
            project = self._open
            self._persist(project)
            self.share_sealed()
            self._open = None
            self._password = None
            self._delete(project.path)

    def _delete(self, workspace: Path, *, ignore_errors: bool = False) -> None:
        """Take a workspace out of open/ with one atomic rename, then delete it as scratch.

        Besides the open project, open/ thus only holds workspaces with changes their container lacks:
        a delete cut short by a crash leaves scratch the next start removes, never a partial workspace
        whose resealing would replace the intact container.
        """
        scratch = self.data_dir / f"{SCRATCH_PREFIX}deleted-{uuid.uuid4().hex}"
        try:
            workspace.rename(scratch)
            _remove(scratch)
        except OSError:
            if not ignore_errors:
                raise

    def discard_current(self, expected_name: str) -> None:
        with self._lock:
            project, _password = self._require_open()
            if project.name != expected_name:
                raise ContainerError("the open project changed during initialization")
            self._open = None
            self._password = None
            self._delete(project.path, ignore_errors=True)
            self._container(project.name).unlink(missing_ok=True)
            shutil.rmtree(project.backups, ignore_errors=True)

    def export_config_backup(self) -> BinaryIO:
        """The exported project file as an open, already unlinked file; it never lingers in the data directory."""
        with self._lock:
            project, password = self._require_open()
            # A project file that its own import rejects would fail only when it is needed for recovery.
            try:
                state = load_state(project.path)
            except StateError as exc:
                raise ContainerError("Export of the project file blocked: the project state is invalid.") from exc
            self._discard_scratch(project.path)
            try:
                self._validate_imported_repository(project.path, state)
            except ContainerError as exc:
                raise ContainerError(
                    f"Export of the project file blocked, because an import would reject it: {exc}"
                ) from exc
            with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX + "export-", dir=self.data_dir) as temporary:
                destination = Path(temporary) / "export.vpsmith.age"
                self._pack(project.path, password, destination)
                return destination.open("rb")

    def import_config_backup(self, artifact: Path, password: str, *, replace: bool = False) -> str:
        """Install a project file; ``replace`` swaps an existing one, whose copy goes to ``<data>/replaced/``.

        Existing safety points in ``backups/<name>/`` stay: after a station loss they come back beside it.
        """
        with self._lock:
            if self._open is not None:
                raise ContainerError("Close the open project first.")
            self._require_sealed()
            self._validate_password(password)
            artifact = Path(artifact)
            if not artifact.is_file():
                raise ContainerError("The project file is missing.")
            with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX + "import-", dir=self.data_dir) as temporary:
                workspace = Path(temporary) / "project"
                self._extract(artifact, password, workspace)
                name = self._validate_import(workspace)
                destination = self._container(name)
                if destination.exists() and not replace:
                    raise ContainerError(f"A project named {name} already exists.")
                self.projects_dir.mkdir(mode=0o700, exist_ok=True)
                temp_destination = self.projects_dir / f".{name}.importing"
                shutil.copyfile(artifact, temp_destination)
                if destination.exists():
                    # A hard link keeps the replaced file without a moment in which the project has none.
                    replaced = self.data_dir / "replaced"
                    replaced.mkdir(mode=0o700, exist_ok=True)
                    os.link(destination, replaced / f"{name}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}{PROJECT_SUFFIX}")
                replace_durably(temp_destination, destination)
            return name

    def _validate_import(self, workspace: Path) -> str:
        """Give the project name of an extracted project file. Raise `ContainerError` if the import refuses it."""
        try:
            # The model rejects input ids that could set Ansible or platform variables.
            state = load_state(workspace)
        except StateError as exc:
            raise ContainerError("The project state in the project file is invalid.") from exc
        self._validate_imported_repository(workspace, state)
        return self._validate_name(state.project_name)

    def _discard_scratch(self, workspace: Path) -> None:
        """Leftovers of interrupted work (decrypted snapshots, Ansible vars, release checkouts) are never sealed.

        Callers hold the project lock, so no request or operation step is using them.
        """
        for path in workspace.glob(SCRATCH_PREFIX + "*"):
            _remove(path)
        if (workspace / "repo" / ".git").is_dir():
            try:
                discard_release_leftovers(GitRepo(workspace / "repo", None, self.execute))
            except GitSyncError as exc:
                raise ContainerError("could not clean up an interrupted release") from exc

    def _pack(self, workspace: Path, password: str, destination: Path) -> None:
        # Apply the reader's link rule before sealing: a container that cannot reopen never replaces one.
        self._validate_extracted_links(workspace)
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX + "pack-", dir=self.data_dir) as temporary:
            work = Path(temporary)
            compressed = self._make_archive(workspace, work)
            encrypted = work / "project.age"
            encrypted_result = self._execute(
                _in_terminal(["age", "-p", "-o", str(encrypted), str(compressed)]),
                "could not encrypt project container",
                input_text=f"{password}\n{password}\n",
            )
            if encrypted_result.returncode != 0 or not encrypted.is_file():
                raise ContainerError("could not encrypt project container")
            temporary_destination = destination.parent / f".{destination.name}.new"
            shutil.copyfile(encrypted, temporary_destination)
            replace_durably(temporary_destination, destination)

    def _make_archive(self, workspace: Path, work: Path) -> Path:
        archive = work / "project.tar"
        compressed = work / "project.tar.zst"
        packed = self._execute(
            ["tar", "-C", str(workspace), "-cf", str(archive), "."], "could not assemble project container"
        )
        if packed.returncode != 0:
            raise ContainerError("could not assemble project container")
        self._validate_archive(archive)
        compressed_result = self._execute(
            ["zstd", "-q", "-o", str(compressed), str(archive)], "could not compress project container"
        )
        if compressed_result.returncode != 0:
            raise ContainerError("could not compress project container")
        return compressed

    def _decrypt(self, artifact: Path, password: str, compressed: Path) -> None:
        decrypted = self._execute(
            _in_terminal(["age", "-d", "-o", str(compressed), str(artifact)]),
            "could not decrypt project container",
            input_text=f"{password}\n",
        )
        if decrypted.returncode != 0 or not compressed.is_file():
            raise ContainerError("Wrong password or damaged file.")

    def _extract(self, artifact: Path, password: str, destination: Path) -> int | None:
        """Unpack, validate and upgrade in scratch space, then rename; returns the format it upgraded from.

        An interrupted or failed open, import or upgrade therefore never leaves a partial workspace.
        """
        with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX + "unpack-", dir=self.data_dir) as temporary:
            work = Path(temporary)
            compressed = work / "project.tar.zst"
            self._decrypt(artifact, password, compressed)
            unpacked = self._unpack_archive(compressed, work)
            self._validate_extracted_links(unpacked)
            self._protect_workspace(unpacked)
            migrated = self._migrate(unpacked)
            unpacked.rename(destination)
        return migrated

    def _unpack_archive(self, compressed: Path, work: Path) -> Path:
        archive = work / "project.tar"
        unpacked = work / "project"
        decompressed = self._execute(
            ["zstd", "-q", "-d", "-f", "-o", str(archive), str(compressed)],
            "project container is invalid",
        )
        if decompressed.returncode != 0:
            raise ContainerError("project container is invalid")
        self._validate_archive(archive)
        unpacked.mkdir(mode=0o700)
        extracted = self._execute(
            # The Studio user owns the files, not the owner in the archive, also as root of a rootless container.
            ["tar", "--no-same-owner", "-C", str(unpacked), "-xf", str(archive)],
            "could not extract project container",
        )
        if extracted.returncode != 0:
            raise ContainerError("could not extract project container")
        return unpacked

    @staticmethod
    def _migrate(workspace: Path) -> int | None:
        try:
            return migrate_project(workspace)
        except FormatError as exc:
            raise ContainerError(str(exc)) from exc

    @staticmethod
    def _validate_archive(archive: Path) -> None:
        try:
            with tarfile.open(archive, "r:") as opened:
                members = opened.getmembers()
        except (OSError, tarfile.TarError) as exc:
            raise ContainerError("project container is not a valid archive") from exc
        _validate_members(members)

    @staticmethod
    def _validate_extracted_links(workspace: Path) -> None:
        """Chained links are only resolvable on the real filesystem."""
        root = Path(os.path.realpath(workspace))
        for path in workspace.rglob("*"):
            if path.is_symlink():
                resolved = Path(os.path.realpath(path))
                if resolved != root and root not in resolved.parents:
                    raise ContainerError("project container contains a link outside the project")

    def _validate_imported_repository(self, workspace: Path, state: State) -> None:
        """A project file is outside input; its Git metadata must neither configure commands nor redirect sync."""
        git_dir = workspace / "repo" / ".git"
        if not git_dir.exists():
            return
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise ContainerError("imported repository .git must be a directory")
        _validate_git_layout(git_dir)
        origins = self._imported_origins(git_dir)
        source = state.source
        expected = [] if source is None or source.kind == "local" else [github_url(source.username, source.repository)]
        if origins != expected:
            raise ContainerError("imported repository origin does not match the project's package source")

    def _imported_origins(self, git_dir: Path) -> list[str]:
        """Give the `remote.origin.url` values. Raise `ContainerError` for a key that `IMPORTED_GIT_CONFIG` refuses."""
        listed = self._execute(
            ["git", "config", "--file", str(git_dir / "config"), "--list", "--null"],
            "could not inspect imported Git configuration",
        )
        if listed.returncode != 0:
            raise ContainerError("imported repository Git configuration is invalid")
        origins = []
        for entry in filter(None, (listed.stdout or "").split("\0")):
            key, _, value = entry.partition("\n")
            key = key.lower()
            if not IMPORTED_GIT_CONFIG.fullmatch(key):
                raise ContainerError(f"imported repository Git configuration key is not allowed: {key}")
            if key == "remote.origin.url":
                origins.append(value)
        return origins

    def _container(self, name: str) -> Path:
        return self.projects_dir / f"{name}{PROJECT_SUFFIX}"

    def _require_open(self) -> tuple[OpenContainer, str]:
        if self._open is None or self._password is None:
            raise ContainerError("No project is open.")
        return self._open, self._password

    def _execute(self, argv, message: str, *, input_text: str | None = None):
        try:
            return self.execute(argv, options=ProcessOptions(input_text=input_text))
        except OSError as exc:
            raise ContainerError(message) from exc

    def _require_sealed(self) -> None:
        if self.unsealed:
            raise ContainerError(f"Project {self.unsealed[0]} is not encrypted yet: encrypt or discard it first.")

    @staticmethod
    def _require_project_state(workspace: Path) -> None:
        try:
            state = load_state(workspace)
        except StateError as exc:
            raise ContainerError(f"The project state of {workspace.name} is invalid") from exc
        if state.project_name != workspace.name:
            raise ContainerError("project container name does not match its contents")

    def _claim_data_dir(self) -> None:
        # Another live Studio process on this data directory owns its open workspace; never touch it.
        self.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
        key = os.path.realpath(self.data_dir)
        with _DATA_LOCKS_GUARD:
            if key not in _DATA_LOCKS:
                descriptor = os.open(Path(key) / "studio.lock", os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(descriptor)
                    raise ContainerError(f"another VPSmith Studio process is already using {self.data_dir}") from None
                _DATA_LOCKS[key] = descriptor  # held until process exit
        # Scratch of an interrupted pack, unpack, export or import holds no state of its own: the
        # sealed container and any workspace in open/ are the only truth. Workspaces stay untouched,
        # and so do safety points and app exports; only their never-published (hidden) files go.
        staged = (*self.backups_root.glob("*/internal/.*"), *self.backups_root.glob("*/module/*/.*"))
        for path in (*self.data_dir.glob(SCRATCH_PREFIX + "*"), *self.projects_dir.glob(".*"), *staged):
            _remove(path)
        self.open_root.mkdir(parents=True, mode=0o700, exist_ok=True)

    @staticmethod
    def _protect_workspace(workspace: Path) -> None:
        os.chmod(workspace, 0o700)
        for path in workspace.rglob("*"):
            if path.is_symlink():
                continue
            os.chmod(path, 0o700 if path.is_dir() else 0o600 | (path.stat().st_mode & 0o100))

    @staticmethod
    def _validate_name(name: object) -> str:
        if not isinstance(name, str) or not PROJECT_NAME.fullmatch(name):
            raise ContainerError(
                "Project name: 1 to 64 letters, digits, dots, hyphens or underscores, starting with a letter or digit."
            )
        return name

    @staticmethod
    def _validate_password(password: object) -> None:
        if not isinstance(password, str) or len(password) < PASSWORD_MIN_LENGTH:
            raise ContainerError("The project password needs at least 12 characters.")
        if any(unicodedata.category(char) == "Cc" for char in password):
            raise ContainerError("The project password must not have control characters.")
        if len(password.encode("utf-8")) > PASSWORD_BYTES:
            raise ContainerError(f"The project password can have at most {PASSWORD_BYTES} bytes (UTF-8).")


def _in_terminal(argv: list[str]) -> list[str]:
    """Give the `script` command that gives `argv` a terminal. age reads a passphrase only from a terminal."""
    return ["script", "-q", "-E", "never", "-e", "-c", shlex.join(argv), "/dev/null"]


def _validate_members(members: list[tarfile.TarInfo]) -> None:
    """Raise `ContainerError` if tar must not extract a member. Tar extracts the members in this sequence."""
    links: set[PurePosixPath] = set()  # the symbolic links of earlier members
    for member in members:
        path = _member_path(member, links)
        if member.issym() or member.islnk():
            _validate_link(member, path, links)
        elif not (member.isfile() or member.isdir()):
            raise ContainerError("project container contains unsupported file type")
        if member.issym():
            links.add(path)


def _member_path(member: tarfile.TarInfo, links: set[PurePosixPath]) -> PurePosixPath:
    """Give the normal path of a member. Raise `ContainerError` if tar must not write to this path."""
    path = PurePosixPath(posixpath.normpath(member.name))
    if path.is_absolute() or ".." in path.parts:
        raise ContainerError("project container contains unsafe path")
    # Tar must not write a member through a symbolic link of an earlier member.
    if not links.isdisjoint(path.parents):
        raise ContainerError("project container contains a path below a link")
    return path


def _validate_link(member: tarfile.TarInfo, path: PurePosixPath, links: set[PurePosixPath]) -> None:
    """Raise `ContainerError` for a link out of the archive, or for a hard link to or through a symbolic link."""
    target = PurePosixPath(member.linkname)
    base = path.parent if member.issym() else PurePosixPath()
    resolved = PurePosixPath(posixpath.normpath(str(base / target)))
    if target.is_absolute() or ".." in resolved.parts:
        raise ContainerError("project container contains unsafe link")
    if member.islnk() and not links.isdisjoint((resolved, *resolved.parents)):
        raise ContainerError("project container contains unsafe link")


def _validate_git_layout(git_dir: Path) -> None:
    """Raise `ContainerError` for Git metadata that git init, clone, commit, fetch or gc does not make."""
    for directory, allowed in (
        (git_dir, IMPORTED_GIT_ENTRIES),
        (git_dir / "info", IMPORTED_GIT_INFO),
        (git_dir / "objects" / "info", IMPORTED_GIT_OBJECT_INFO),
    ):
        unexpected = _first_unexpected(directory, allowed)
        if unexpected is not None:
            raise ContainerError(f"imported repository .git layout is not allowed: {directory.name}/{unexpected}")
    # Nested repositories (submodules, embedded .git files) carry their own configuration.
    if any(path != git_dir for path in git_dir.parent.rglob(".git")):
        raise ContainerError("imported repository contains a nested Git repository")
    hooks = git_dir / "hooks"
    if hooks.is_dir() and any(not item.name.endswith(".sample") for item in hooks.iterdir()):
        raise ContainerError("imported repository contains Git hooks; remove repo/.git/hooks/* before export")


def _first_unexpected(directory: Path, allowed: frozenset[str]) -> str | None:
    """Give the first name in `directory` that `allowed` does not contain, in the sequence of `sorted`."""
    if not directory.is_dir():
        return None
    return min((item.name for item in directory.iterdir() if item.name not in allowed), default=None)
