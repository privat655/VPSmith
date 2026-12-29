import hashlib
import json
import posixpath
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .external import ExternalStore
from .external_backups import ExternalBackup, ExternalBackups
from .files import replace_durably, write_durably
from .history import read_history
from .manifest import ModulePackage
from .migrations import SNAPSHOT_STEPS, FormatError, upgrade_document
from .runner import run_operation
from .secrets import local_age_recipient
from .storage_settings import LOCAL, BackupPlan, StorageSettings
from .tools import run, stream

INTERNAL_SNAPSHOT_SCHEMA = 3
SNAPSHOT_SUFFIX = ".tar.age"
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
    places: tuple[str, ...] = (LOCAL,)


@dataclass(frozen=True, slots=True)
class ModuleArtifact:
    name: str
    size: int
    created: str
    places: tuple[str, ...] = (LOCAL,)


@dataclass(frozen=True, slots=True)
class BackupPlaces:
    """Where the backups of a project go, and its external storages. Without them, all stay on this machine."""

    settings: StorageSettings = StorageSettings()
    stores: dict[str, ExternalStore] = field(default_factory=dict)


ONLY_LOCAL = BackupPlaces()


@dataclass(frozen=True, slots=True)
class BackupTools:
    """The functions and the places that the backups of a project use. Tests give fakes.

    `release_resolver` gives the release of a package version, and `output_callback` gets the output.
    """

    release_resolver: Callable | None = None
    operation_runner: Callable = run_operation
    execute: Callable = run
    stream: Callable = stream
    output_callback: Callable | None = None
    places: BackupPlaces = ONLY_LOCAL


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

    A safety point can also, or only, be in an external storage (``external_backups``). The path of its archive in
    ``internal_dir`` then still names it, also if this machine does not have the file.
    """

    def __init__(self, data_dir: Path, *, backups: Path, tools: BackupTools = DEFAULT_TOOLS):
        self.data_dir = Path(data_dir)
        self.internal_dir = Path(backups) / "internal"
        self.module_dir = Path(backups) / "module"
        self.index_dir = self.data_dir / "snapshot-index"
        self.tools = tools
        self.settings = tools.places.settings
        self.external: ExternalBackups | None = None  # `BackupManager` gives it the target that it needs

    def _external(self) -> dict[str, ExternalBackup]:
        """The external safety points by file name."""
        found = {} if self.external is None else self.external.backups()
        return {name: backup for name, backup in found.items() if name.endswith(SNAPSHOT_SUFFIX)}

    def _publish(self, destination: Path, staged: Path, manifest: dict, keep: str | None = None) -> None:
        """Publish an encrypted archive with one rename, then delete the expired ones of its package on this machine."""
        _move_staged(staged, destination)
        self._cache(destination, manifest)
        self._expire_local(manifest["package_id"], keep)

    def _expire_local(self, package_id: str, keep: str | None = None) -> None:
        for name in self._expired(package_id, LOCAL) - {keep}:
            self._delete_local(name)

    def _expired(self, package_id: str, place: str) -> set[str]:
        """The safety points of the package that the settings do not keep at the place any more.

        The one from before an update that has not succeeded yet never expires.
        """
        own = [entry for entry in self.snapshots() if entry.info and entry.info.package_id == package_id]
        first_attempt = self._first_update_attempt(package_id, own)
        return {entry.name for entry in expired_copies(self.settings, own, place) if entry is not first_attempt}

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
        here = bool(name) and _is_stored(artifact, name)
        if not here and name not in self._external():
            raise BackupError("internal snapshot not found")
        return artifact

    def fingerprint(self, artifact: Path) -> str:
        """Changes if the content of the safety point changes: a plan binds to it."""
        if not artifact.is_file():
            return ",".join(snapshot_id for _place, snapshot_id in self._external()[artifact.name].copies)
        with artifact.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def snapshots(self) -> list[SnapshotEntry]:
        """Newest first, from the cached manifests; the archives decide what exists.

        An archive without a cached manifest (newer than an imported project file, or copied in)
        has its manifest decrypted once; one this project cannot decrypt is listed without it.
        """
        external = self._external()
        names = {artifact.name for artifact in self.internal_dir.glob(f"*{SNAPSHOT_SUFFIX}")} | set(external)
        entries = [self._entry(self.internal_dir / name, external.get(name)) for name in names]
        if self.index_dir.is_dir():
            self._prune_index(names)
        # File names carry a random suffix; only the recorded time orders them.
        return sorted(
            entries, key=lambda entry: (entry.info.created_at if entry.info else "", entry.name), reverse=True
        )

    def _entry(self, artifact: Path, external: ExternalBackup | None) -> SnapshotEntry:
        restored = self._index(artifact, ".restored")
        restored_at = restored.read_text(encoding="utf-8").strip() if restored.is_file() else None
        copies = external.places if external else ()
        if not artifact.is_file():
            return SnapshotEntry(
                artifact.name, self._external_info(artifact, external), restored_at, external.size_bytes, copies
            )
        try:
            info = self.snapshot_listing(artifact)
        except BackupError:
            info = self._recover_listing(artifact)
        return SnapshotEntry(artifact.name, info, restored_at, artifact.stat().st_size, (LOCAL, *copies))

    def _external_info(self, artifact: Path, external: ExternalBackup) -> SnapshotInfo | None:
        try:
            manifest = self._validate_manifest_dict(external.manifest)
        except BackupError:
            return None
        return self._snapshot_info(artifact, manifest, external.size_bytes)

    def _prune_index(self, names: set[str]) -> None:
        """Delete the index entries of the archives that are not in `names`.

        Keep the dot files, because they are the temporary files of `write_durably`.
        """
        for cached in self.index_dir.iterdir():
            archive = cached.name.removesuffix(".manifest.json").removesuffix(".restored")
            if not cached.name.startswith(".") and archive not in names:
                cached.unlink(missing_ok=True)

    def delete_snapshot(self, name: str) -> None:
        """Delete a safety point everywhere. The settings can keep an external copy for some days (`undelete`)."""
        artifact = self.snapshot(name)
        if name in self._external():
            self.external.delete(name, self.settings.keep_deleted_days)
        self._delete_local(artifact.name)

    def deleted_snapshots(self) -> list[tuple[SnapshotEntry, str]]:
        """The external safety points that the user can still get back, with the time when that ends."""
        found = {} if self.external is None else self.external.deleted()
        days = timedelta(days=self.settings.keep_deleted_days)
        entries = [
            (self._entry(self.internal_dir / name, backup), (datetime.fromisoformat(since) + days).isoformat())
            for name, (backup, since) in found.items()
        ]
        return sorted((item for item in entries if item[0].info), key=lambda item: item[1], reverse=True)

    def undelete_snapshot(self, name: str) -> None:
        if self.external is None or name not in self.external.deleted():
            raise BackupError("internal snapshot not found")
        self.external.undelete(name)

    def places(self, name: str) -> tuple[str, ...]:
        external = self._external().get(name)
        return (*((LOCAL,) if (self.internal_dir / name).is_file() else ()), *(external.places if external else ()))

    def _delete_local(self, name: str) -> None:
        artifact = self.internal_dir / name
        artifact.unlink(missing_ok=True)
        if name not in self._external():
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
        for backup in self._external_exports().values():
            package_id, created = backup.manifest["export"], backup.manifest["created_at"]
            groups.setdefault(package_id, []).append(
                ModuleArtifact(backup.name, backup.size_bytes, created, backup.places)
            )
        for artifacts in groups.values():
            artifacts.sort(key=lambda artifact: artifact.created, reverse=True)  # stable: the older sort stays
        return dict(sorted(groups.items()))

    def _external_exports(self) -> dict[str, ExternalBackup]:
        found = {} if self.external is None else self.external.backups()
        return {name: backup for name, backup in found.items() if "export" in backup.manifest}

    def open_module_backup(self, package_id: str, name: str) -> BinaryIO:
        """The plaintext app export as an open, already unlinked file: nothing stays on disk after reading."""
        with self._decrypted(self._module_backup(package_id, name), "module-backup.tar.zst") as plain:
            return plain.open("rb")

    def external_export(self, package_id: str, name: str) -> tuple[list[str], dict[str, str | None]] | None:
        """The command that gives an external app export as a tar archive, or None if this machine has the export."""
        backup = self._external_exports().get(name)
        if backup is None or backup.manifest["export"] != package_id:
            return None
        return self.external.archive_command(name)

    def delete_module_backup(self, package_id: str, name: str) -> None:
        if self.external_export(package_id, name) is None:
            self._module_backup(package_id, name).unlink()
        else:
            self.external.delete(name, keep_days=0)

    def _module_backup(self, package_id: str, name: str) -> Path:
        artifact = self.module_dir / package_id / name
        if not _is_stored(artifact, package_id, name):
            raise BackupError("module backup not found")
        return artifact

    def _publish_export(self, destination: Path, staged: Path) -> None:
        """Publish an encrypted app export with one rename, then keep the newest of its package."""
        _move_staged(staged, destination)
        self._expire_exports(destination.parent.name)

    def _expire_exports(self, package_id: str) -> None:
        for name in self._expired_exports(package_id, LOCAL):
            (self.module_dir / package_id / name).unlink()

    def _expired_exports(self, package_id: str, place: str) -> set[str]:
        return {item.name for item in surplus(self.module_backups().get(package_id, []), self.settings.manual, place)}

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
        return self._artifact_info(Path(artifact), self._snapshot_manifest(artifact))

    def _artifact_info(self, artifact: Path, manifest: dict) -> SnapshotInfo:
        size = None if artifact.is_file() else self._external()[artifact.name].size_bytes
        return self._snapshot_info(artifact, manifest, size)

    def _snapshot_manifest(self, artifact: Path) -> dict:
        """The archive's own manifest (its first member); the rest of the snapshot is never decrypted."""
        external = None if Path(artifact).is_file() else self._external().get(Path(artifact).name)
        if external is not None:
            return self._validate_manifest_dict(external.manifest)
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
    def _snapshot_info(artifact: Path, manifest: dict, size_bytes: int | None = None) -> SnapshotInfo:
        return SnapshotInfo(
            artifact,
            manifest["package_id"],
            manifest["package_version"],
            manifest["release_tag"],
            tuple(manifest["persistent_paths"]),
            manifest["created_at"],
            manifest["cause"],
            artifact.stat().st_size if size_bytes is None else size_bytes,
        )

    def _assemble(self, work: Path, manifest: dict) -> Path:
        """Put the manifest of a new safety point and its storage archive together in `snapshot.tar` in `work`."""
        (work / "manifest.json").write_text(_json_line(manifest), encoding="utf-8")
        plain = work / "snapshot.tar"
        self._command(
            ["tar", "-C", str(work), "-cf", str(plain), "manifest.json", "storage.tar.zst"],
            "could not assemble internal snapshot",
        )
        return plain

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


def surplus(items: list, plan: BackupPlan, place: str) -> list:
    """The items, newest first, whose copy at the place is more than the plan keeps.

    Each place of the plan counts only its own copies: a storage that missed some backups keeps its older ones. A place
    that the plan does not use any more also counts the newer backups at the other places, thus they replace its own.
    """
    counted = [item for item in items if place in item.places] if place in plan.places else items
    return [item for item in counted[plan.keep :] if place in item.places]


def expired_copies(settings: StorageSettings, entries: list[SnapshotEntry], place: str) -> list[SnapshotEntry]:
    """The surplus safety points of one package at the place, counted for each cause."""
    return [
        entry
        for cause in sorted(CAUSES)
        for entry in surplus([item for item in entries if item.info.cause == cause], settings.plan(cause), place)
    ]


def manifest_of(package: ModulePackage, inputs: dict, cause: str) -> dict:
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
