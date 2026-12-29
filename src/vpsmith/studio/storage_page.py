"""The values of the pages about external storages, and the names of the places of a backup."""

import shutil

from vpsmith.platform.backup import ModuleArtifact, SnapshotEntry, expired_copies, surplus
from vpsmith.platform.project_copies import read_copies
from vpsmith.platform.storage_settings import LOCAL, StorageSettings
from vpsmith.platform.workspace import Workspace

from .i18n import _

KEEP_CHOICES = (1, 2, 3, 5, 10, 20, 50, 100)
KEEP_DELETED_CHOICES = (0, 7, 30, 90)


def place_names(settings: StorageSettings) -> dict[str, str]:
    """The name of each place. Two storages of the same provider also show their buckets."""
    names = [storage.name for storage in settings.storages]
    return {LOCAL: _("Dieser Rechner")} | {
        storage.id: f"{storage.name} ({storage.bucket})" if names.count(storage.name) > 1 else storage.name
        for storage in settings.storages
    }


def storage_values(ws: Workspace, settings: StorageSettings | None = None) -> dict:
    """The settings, the names of the places, and the space that all kept backups need with these settings."""
    settings = settings or ws.state.storage
    snapshots = [entry for entry in ws.backups(with_target=False).snapshots() if entry.info]
    copies = read_copies(ws.backups_dir)
    return {
        "settings": settings,
        "places": place_names(settings),
        "copies": [(storage, copies.get(storage, {})) for storage in settings.project_file],
        "keep_choices": sorted({*KEEP_CHOICES, settings.update.keep, settings.manual.keep}),
        "keep_deleted_choices": sorted({*KEEP_DELETED_CHOICES, settings.keep_deleted_days}),
        "newest_bytes": _newest_bytes(snapshots),
        "free_bytes": shutil.disk_usage(ws.backups_dir).free,
    }


def _newest_bytes(snapshots: list[SnapshotEntry]) -> int:
    """The size of one backup of each package, from its newest one."""
    newest: dict[str, int] = {}
    for entry in snapshots:  # newest first
        newest.setdefault(entry.info.package_id, entry.size_bytes)
    return sum(newest.values())


def removed_by(settings: StorageSettings, snapshots: list[SnapshotEntry]) -> list[SnapshotEntry]:
    """The backups that the next backup of their package deletes at each of their places."""
    packages: dict[str, list[SnapshotEntry]] = {}
    for entry in (item for item in snapshots if item.info):
        packages.setdefault(entry.info.package_id, []).append(entry)
    return [
        entry
        for own in packages.values()
        for entry in own
        if all(entry in expired_copies(settings, own, place) for place in entry.places)
    ]


def removed_exports(settings: StorageSettings, exports: dict[str, list[ModuleArtifact]]) -> list[ModuleArtifact]:
    """The app exports that go in the same way."""
    return [
        artifact
        for own in exports.values()
        for artifact in own
        if all(artifact in surplus(own, settings.manual, place) for place in artifact.places)
    ]
