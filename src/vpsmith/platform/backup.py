import json
import posixpath
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .files import replace_durably, write_durably
from .history import read_history
from .manifest import ModulePackage
from .migrations import SNAPSHOT_STEPS, FormatError, upgrade_document
from .runner import run_operation
from .secrets import local_age_recipient
from .tools import run, stream

INTERNAL_SNAPSHOT_SCHEMA = 3
# The newest safety points and app exports kept per package; creating one deletes the older ones,
# except the safety point from before an update that has not succeeded yet.
RETENTION = 5
CAUSES = frozenset({"manual", "update"})
MANIFEST_KEYS = frozenset(
    {
        "schema",
        "package_id",
        "package_version",
        "release_tag",
        "release_commit",
        "kind",
        "inputs",
        "persistent_paths",
        "created_at",
        "cause",
    }
)


class BackupError(RuntimeError):
    """A project-local backup action cannot be completed safely."""


class SnapshotUnhealthy(BackupError):
    """The safety point is published, but its package did not start again or failed its validation."""


class RestoredUnhealthy(BackupError):
    """The data and the release of the safety point are on the target again, but the package failed its validation."""


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    artifact: Path
    package_id: str
    package_version: str
    release_tag: str
    persistent_paths: tuple[str, ...]
    created_at: str
    cause: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    name: str
    info: SnapshotInfo | None  # None: this project's key cannot decrypt the archive, or it is damaged
    restored_at: str | None
    size_bytes: int


@dataclass(frozen=True, slots=True)
class ModuleArtifact:
    name: str
    size: int
    created: str


@dataclass(frozen=True, slots=True)
class BackupTools:
    """The functions that the backups of a project use. Tests give fakes.

    `release_resolver` gives the release of a package version, and `output_callback` gets the output.
    """

    release_resolver: Callable | None = None
    operation_runner: Callable = run_operation
    execute: Callable = run
    stream: Callable = stream
    output_callback: Callable | None = None


DEFAULT_TOOLS = BackupTools()


class _StrictTarInfo(tarfile.TarInfo):
    """A member of a storage archive. A damaged header is an error, not the end of the archive.

    `tarfile` stops at a damaged header without an error. GNU tar on the target goes to the next valid header and
    extracts the members after it. Thus Studio must not accept an archive that has a damaged header.
    """

    @classmethod
    def fromtarfile(cls, tarfile_):
        try:
            return super().fromtarfile(tarfile_)
        except tarfile.InvalidHeaderError as exc:
            raise tarfile.ReadError(f"damaged header: {exc}") from exc


def backup_required_for_update(installed: ModulePackage | None, candidate: ModulePackage) -> bool:
    return bool(
        installed is not None
        and installed.id == candidate.id
        and installed.release_tag != candidate.release_tag
        and (installed.persistent_paths or candidate.persistent_paths)
    )


class BackupStore:
    """Safety points (internal snapshots) and app exports of one project.

    Archives live in ``backups`` beside the project container, encrypted to the project's
    age identity, so persisting the container never re-encrypts VPS data. The archives are
    the truth; the (password-encrypted) project workspace only caches their manifests.
    """

    def __init__(self, data_dir: Path, *, backups: Path, tools: BackupTools = DEFAULT_TOOLS):
        self.data_dir = Path(data_dir)
        self.internal_dir = Path(backups) / "internal"
        self.module_dir = Path(backups) / "module"
        self.index_dir = self.data_dir / "snapshot-index"
        self.tools = tools

    def _publish(self, destination: Path, staged: Path, manifest: dict, keep: str | None = None) -> None:
        """Publish an encrypted archive with one rename, then keep the newest of its package (``RETENTION``).

        The retention never deletes ``keep``, the safety point a restore is about to restore.
        """
        _move_staged(staged, destination)
        self._cache(destination, manifest)
        package_id = manifest["package_id"]
        kept = [entry for entry in self.snapshots() if entry.info and entry.info.package_id == package_id]
        first_attempt = self._first_update_attempt(package_id, kept)
        for entry in kept[RETENTION:]:
            if entry is not first_attempt and entry.name != keep:
                self.delete_snapshot(entry.name)

    def _first_update_attempt(self, package_id: str, entries: list[SnapshotEntry]) -> SnapshotEntry | None:
        """The safety point taken before the first update attempt since the package last applied successfully.

        Retried updates must not evict it: a failed attempt may have changed the data that later safety
        points copy. History and manifests both record UTC ISO timestamps, so they compare as text; a
        safety point from the second an apply finished in counts as taken before it.
        """
        since = max(
            (
                entry.get("finished_at", "")
                for entry in read_history(self.data_dir)
                if (entry.get("operation"), entry.get("status"), entry.get("package_id"))
                == ("apply", "success", package_id)
            ),
            default="",
        )
        attempts = [entry for entry in entries if entry.info.cause == "update" and entry.info.created_at > since]
        return attempts[-1] if attempts else None

    # Listing and lookup ---------------------------------------------------------------
    def snapshot(self, name: str) -> Path:
        """An existing internal snapshot by file name; never a path from outside the store."""
        artifact = self.internal_dir / name
        if not name or not _is_stored(artifact, name):
            raise BackupError("internal snapshot not found")
        return artifact

    def snapshots(self) -> list[SnapshotEntry]:
        """Newest first, from the cached manifests; the archives decide what exists.

        An archive without a cached manifest (newer than an imported project file, or copied in)
        has its manifest decrypted once; one this project cannot decrypt is listed without it.
        """
        entries = [self._entry(artifact) for artifact in self.internal_dir.glob("*.tar.age")]
        if self.index_dir.is_dir():
            self._prune_index({entry.name for entry in entries})
        # File names carry a random suffix; only the recorded time orders them.
        return sorted(
            entries, key=lambda entry: (entry.info.created_at if entry.info else "", entry.name), reverse=True
        )

    def _entry(self, artifact: Path) -> SnapshotEntry:
        try:
            info = self.snapshot_listing(artifact)
        except BackupError:
            info = self._recover_listing(artifact)
        restored = self._index(artifact, ".restored")
        restored_at = restored.read_text(encoding="utf-8").strip() if restored.is_file() else None
        return SnapshotEntry(artifact.name, info, restored_at, artifact.stat().st_size)

    def _prune_index(self, names: set[str]) -> None:
        """Delete the index entries of the archives that are not in `names`.

        Keep the dot files, because they are the temporary files of `write_durably`.
        """
        for cached in self.index_dir.iterdir():
            archive = cached.name.removesuffix(".manifest.json").removesuffix(".restored")
            if not cached.name.startswith(".") and archive not in names:
                cached.unlink(missing_ok=True)

    def delete_snapshot(self, name: str) -> None:
        artifact = self.snapshot(name)
        artifact.unlink()
        for suffix in (".manifest.json", ".restored"):
            self._index(artifact, suffix).unlink(missing_ok=True)

    def mark_restored(self, artifact: Path) -> None:
        self.index_dir.mkdir(mode=0o700, exist_ok=True)
        self._index(artifact, ".restored").write_text(
            datetime.now(UTC).isoformat(timespec="seconds") + "\n", encoding="utf-8"
        )

    def module_backups(self) -> dict[str, list[ModuleArtifact]]:
        """Newest first per package (file names carry a random suffix)."""
        groups: dict[str, list[ModuleArtifact]] = {}
        stats = ((artifact, artifact.stat()) for artifact in self.module_dir.glob("*/*.tar.zst.age"))
        for artifact, stat in sorted(stats, key=lambda item: item[1].st_mtime_ns, reverse=True):
            groups.setdefault(artifact.parent.name, []).append(
                ModuleArtifact(
                    artifact.name,
                    stat.st_size,
                    datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds"),
                )
            )
        return dict(sorted(groups.items()))

    def open_module_backup(self, package_id: str, name: str) -> BinaryIO:
        """The plaintext app export as an open, already unlinked file: nothing stays on disk after reading."""
        with self._decrypted(self._module_backup(package_id, name), "module-backup.tar.zst") as plain:
            return plain.open("rb")

    def delete_module_backup(self, package_id: str, name: str) -> None:
        self._module_backup(package_id, name).unlink()

    def _module_backup(self, package_id: str, name: str) -> Path:
        artifact = self.module_dir / package_id / name
        if not _is_stored(artifact, package_id, name):
            raise BackupError("module backup not found")
        return artifact

    def _publish_export(self, destination: Path, staged: Path) -> None:
        """Publish an encrypted app export with one rename, then keep the newest of its package (`RETENTION`)."""
        _move_staged(staged, destination)
        for older in self.module_backups().get(destination.parent.name, [])[RETENTION:]:
            (destination.parent / older.name).unlink()

    def _index(self, artifact: Path, suffix: str = ".manifest.json") -> Path:
        return self.index_dir / (Path(artifact).name + suffix)

    def _cache(self, artifact: Path, manifest: dict) -> None:
        """Best effort: a listing decrypts the archive's own manifest again when the entry is missing."""
        try:
            self.index_dir.mkdir(mode=0o700, exist_ok=True)
            write_durably(self._index(artifact), _json_line(manifest).encode())
        except OSError:
            pass

    def _recover_listing(self, artifact: Path) -> SnapshotInfo | None:
        try:
            manifest = self._snapshot_manifest(artifact)
        except BackupError:
            return None
        self._cache(artifact, manifest)
        return self._snapshot_info(artifact, manifest)

    @contextmanager
    def _decrypted(self, artifact: Path, name: str):
        _require_artifact(artifact)
        with tempfile.TemporaryDirectory(prefix="vpsmith-decrypt-", dir=self.data_dir) as temporary:
            plain = Path(temporary) / name
            self._command(
                [*self._decrypt_command(), "--output", str(plain), str(artifact)], "could not decrypt backup artifact"
            )
            yield plain

    def _encrypt(self, plain: Path, destination: Path) -> Path:
        """Encrypt to a hidden file beside ``destination``; one rename publishes it, so listings never see a part."""
        recipient = local_age_recipient(self.data_dir, execute=self.tools.execute)
        staged = destination.with_name(f".{destination.name}.new")
        try:
            self._command(
                ["age", "--recipient", recipient, "--output", str(staged), str(plain)],
                "could not encrypt backup artifact",
            )
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        return staged

    def _decrypting(self, artifact: Path):
        """The plaintext of an internal snapshot as a one-pass stream; it never lands on disk as a whole."""
        _require_artifact(artifact)
        return self.tools.stream([*self._decrypt_command(), artifact])

    def _decrypt_command(self) -> list[str]:
        return ["age", "--decrypt", "--identity", str(self.data_dir / "age" / "identity.txt")]

    def snapshot_info(self, artifact: Path) -> SnapshotInfo:
        """Read the manifest of an encrypted internal snapshot without restoring it."""
        return self._snapshot_info(Path(artifact), self._snapshot_manifest(artifact))

    def _snapshot_manifest(self, artifact: Path) -> dict:
        """The archive's own manifest (its first member); the rest of the snapshot is never decrypted."""
        try:
            with self._decrypting(artifact) as plain, tarfile.open(fileobj=plain, mode="r|") as opened:
                member = opened.next()
                if not _is_file_member(member, {"manifest.json"}):
                    raise BackupError("internal snapshot manifest is missing")
                raw = json.loads(opened.extractfile(member).read().decode("utf-8"))
        except (OSError, tarfile.TarError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupError("internal snapshot manifest is invalid") from exc
        return self._validate_manifest_dict(raw)

    def snapshot_listing(self, artifact: Path) -> SnapshotInfo:
        artifact = Path(artifact)
        if not artifact.is_file():
            raise BackupError("internal snapshot does not exist")
        return self._snapshot_info(artifact, self._read_manifest(self._index(artifact)))

    @staticmethod
    def _snapshot_info(artifact: Path, manifest: dict) -> SnapshotInfo:
        return SnapshotInfo(
            artifact,
            manifest["package_id"],
            manifest["package_version"],
            manifest["release_tag"],
            tuple(manifest["persistent_paths"]),
            manifest["created_at"],
            manifest["cause"],
            artifact.stat().st_size,
        )

    def _assemble(self, work: Path, package: ModulePackage, inputs: dict, cause: str) -> tuple[Path, dict]:
        """Put the manifest of a new safety point and its storage archive together in `snapshot.tar` in `work`.

        Give the path of `snapshot.tar` and the manifest.
        """
        manifest = _manifest(package, inputs, cause)
        (work / "manifest.json").write_text(_json_line(manifest), encoding="utf-8")
        plain = work / "snapshot.tar"
        self._command(
            ["tar", "-C", str(work), "-cf", str(plain), "manifest.json", "storage.tar.zst"],
            "could not assemble internal snapshot",
        )
        return plain, manifest

    def _command(self, argv: list, message: str) -> None:
        """Do a local command. Raise `BackupError` with `message` if it does not start or its exit code is not 0."""
        try:
            completed = self.tools.execute(argv)
        except OSError as exc:
            raise BackupError(message) from exc
        if completed.returncode != 0:
            raise BackupError(message)

    def _extract_snapshot(self, artifact: Path, destination: Path) -> None:
        """Decrypt and unpack in one pass: exactly one manifest.json and one storage.tar.zst."""
        expected = {"manifest.json", "storage.tar.zst"}
        try:
            with self._decrypting(artifact) as plain, tarfile.open(fileobj=plain, mode="r|") as opened:
                for member in opened:
                    if not _is_file_member(member, expected):
                        raise BackupError("internal snapshot contains unexpected content")
                    expected.discard(member.name)
                    opened.extract(member, destination, filter="data")
        except (OSError, tarfile.TarError) as exc:
            raise BackupError("internal snapshot is not a valid tar archive") from exc

    def _validate_storage_archive(self, archive: Path, persistent_paths: tuple[str, ...]) -> None:
        try:
            with (
                self.tools.stream(["zstd", "-q", "-dc", archive]) as data,
                tarfile.open(fileobj=data, mode="r|", tarinfo=_StrictTarInfo) as opened,
            ):
                members = list(opened)  # headers only: the data is read past, never stored
        except (OSError, tarfile.TarError) as exc:
            raise BackupError("internal snapshot storage archive is invalid") from exc
        # All links up front: a link is followed at use time, not at its archive position.
        links = {member.name.rstrip("/") for member in members if member.issym()}
        for member in members:
            self._validate_storage_member(member, persistent_paths, links)

    @staticmethod
    def _validate_storage_member(
        member: tarfile.TarInfo, persistent_paths: tuple[str, ...], links: set[str] | None = None
    ) -> None:
        """Validate one member. `links` holds the symlinks of the archive, so that a chain cannot redirect a path."""
        links = set() if links is None else links
        prefixes = tuple(path.lstrip("/").rstrip("/") for path in persistent_paths)
        path = _member_path(member, prefixes, links)
        if not _is_supported(member):
            raise BackupError("storage archive contains an unsupported file type")
        if member.issym() or member.islnk():
            _validate_link(member, path, prefixes, links)

    @staticmethod
    def _read_json(path: Path, message: str) -> object:
        """The JSON value in the file. Raise `BackupError` with `message` for an `OSError` or a `JSONDecodeError`."""
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BackupError(message) from exc

    @staticmethod
    def _read_manifest(path: Path) -> dict:
        return BackupStore._validate_manifest_dict(
            BackupStore._read_json(path, "internal snapshot manifest is invalid")
        )

    @staticmethod
    def _validate_manifest_dict(raw: object) -> dict:
        try:
            raw = upgrade_document(raw, INTERNAL_SNAPSHOT_SCHEMA, SNAPSHOT_STEPS, "The backup")
        except FormatError as exc:
            raise BackupError(str(exc)) from exc
        if not _has_manifest_schema(raw):
            raise BackupError("internal snapshot manifest schema is invalid")
        if not isinstance(raw["inputs"], dict) or not isinstance(raw["persistent_paths"], list):
            raise BackupError("internal snapshot manifest values are invalid")
        return raw

    @staticmethod
    def _validate_manifest(manifest: dict, package: ModulePackage) -> None:
        if any(manifest[key] != value for key, value in _release_identity(package).items()):
            raise BackupError("internal snapshot does not match its immutable Git release")


def _manifest(package: ModulePackage, inputs: dict, cause: str) -> dict:
    """The manifest of a new safety point."""
    return {
        "schema": INTERNAL_SNAPSHOT_SCHEMA,
        **_release_identity(package),
        "inputs": inputs,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cause": cause if cause in CAUSES else "manual",
    }


def _release_identity(package: ModulePackage) -> dict:
    """The values of a manifest that identify the release of the package. A restore uses only this release."""
    return {
        "package_id": package.id,
        "package_version": package.version,
        "release_tag": package.release_tag,
        "release_commit": package.release_commit,
        "kind": package.kind,
        "persistent_paths": list(package.persistent_paths),
    }


def _has_manifest_schema(raw: object) -> bool:
    return (
        isinstance(raw, dict)
        and set(raw) == MANIFEST_KEYS
        and raw.get("schema") == INTERNAL_SNAPSHOT_SCHEMA
        and isinstance(raw.get("created_at"), str)
        and raw.get("cause") in CAUSES
    )


def _is_stored(artifact: Path, *names: str) -> bool:
    """True if each of `names` is a plain file name and `artifact` is a file."""
    return all(Path(name).name == name for name in names) and artifact.is_file()


def _is_file_member(member: tarfile.TarInfo | None, names: set[str]) -> bool:
    return member is not None and member.name in names and member.isfile()


def _require_artifact(artifact: Path) -> None:
    if not Path(artifact).is_file():
        raise BackupError("backup artifact does not exist")


def _json_line(document: dict) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"


def _move_staged(staged: Path, destination: Path) -> None:
    try:
        replace_durably(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def _member_path(member: tarfile.TarInfo, prefixes: tuple[str, ...], links: set[str]) -> PurePosixPath:
    """The path of a storage member. Raise `BackupError` if a restore must not write to this path."""
    path = PurePosixPath(member.name)
    if _is_unsafe(path):
        raise BackupError("storage archive contains an unsafe path")
    if any(str(parent) in links for parent in path.parents):
        raise BackupError("storage archive contains a path below a link")
    if not _is_declared(member.name.rstrip("/"), prefixes):
        raise BackupError("storage archive contains an undeclared path")
    return path


def _is_unsafe(path: PurePosixPath) -> bool:
    return path.is_absolute() or ".." in path.parts or not path.parts


def _is_declared(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def _is_supported(member: tarfile.TarInfo) -> bool:
    """True for a file, a folder or a link. A sparse member is not supported: GNU tar can give it a different name."""
    sparse = member.issparse() or any(key.startswith("GNU.sparse.") for key in member.pax_headers)
    return not sparse and (member.isfile() or member.isdir() or member.issym() or member.islnk())


def _validate_link(member: tarfile.TarInfo, path: PurePosixPath, prefixes: tuple[str, ...], links: set[str]) -> None:
    """Raise `BackupError` for a link out of the declared paths, through a link, or a hard link to a link."""
    target = PurePosixPath(member.linkname)
    if target.is_absolute():
        raise BackupError("storage archive contains an unsafe link")
    base = path.parent if member.issym() else PurePosixPath()
    _walk_link(base, target, links)
    resolved = posixpath.normpath(str(base / target))
    if not _is_declared(resolved, prefixes):
        raise BackupError("storage archive contains an unsafe link")
    if member.islnk() and resolved in links:
        raise BackupError("storage archive contains a hard link to a link")


def _walk_link(base: PurePosixPath, target: PurePosixPath, links: set[str]) -> None:
    """Go to the target of a link as the file system does. A step through a link of the archive is a chain."""
    parts = base.parts
    for number, part in enumerate(target.parts, start=1):
        parts = _link_step(parts, part)
        if number < len(target.parts) and "/".join(parts) in links:
            raise BackupError("storage archive contains a chained link")


def _link_step(parts: tuple[str, ...], part: str) -> tuple[str, ...]:
    """The path after one step to the target of a link. Raise `BackupError` for a step above the archive."""
    if part != "..":
        return (*parts, part)
    if not parts:
        raise BackupError("storage archive contains an unsafe link")
    return parts[:-1]
