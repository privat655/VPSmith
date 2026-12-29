"""The backups of a project in its external storages.

The target writes each backup straight into the restic repository of a storage (``automation/external.yml``), so its data
never lands on the station. The first pass copies the data while the package runs. The second pass only copies what
changed since then, and it runs while the package is stopped. Thus the package stops for a short time.

A backup is a restic snapshot with two tags: its name and its manifest. Until it is complete, it also has the tag
``DRAFT``: a cancelled operation can never leave a backup that looks complete. The project keeps the list of the backups
in ``external.json``, so its pages need no connection. The repositories are the truth, and ``refresh`` reads them again.
"""

import base64
import binascii
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .external import ExternalError, ExternalStore
from .files import write_durably

INDEX_FILE = "external.json"
DRAFT = "vpsmith-draft"
NAME_TAG = "vpsmith-name="
MANIFEST_TAG = "vpsmith-manifest="
INCOMPLETE = 3  # restic could not read some files. That is normal while the package still changes its data.


@dataclass(frozen=True, slots=True)
class ExternalBackup:
    """One backup and the storages that have it."""

    name: str
    manifest: dict
    size_bytes: int
    copies: tuple[tuple[str, str], ...]  # (storage id, restic snapshot id)

    @property
    def places(self) -> tuple[str, ...]:
        return tuple(storage_id for storage_id, _snapshot_id in self.copies)


@dataclass(frozen=True, slots=True)
class Source:
    """The paths on the target that a backup copies. restic compares the backups of the same package and paths."""

    package_id: str
    paths: tuple[str, ...]

    def backup(self, tags: list[str]) -> list[str]:
        tagged = (part for tag in tags for part in ("--tag", tag))
        return ["restic", "backup", "--quiet", "--host", self.package_id, *tagged, *self.paths]


class ExternalBackups:
    """`on_target` does the playbook `external.yml` with values and secrets. It raises an `ExternalError` if it fails.

    The list of the backups needs no target.
    """

    def __init__(
        self,
        data_dir: Path,
        stores: dict[str, ExternalStore],
        on_target: Callable[[dict, dict], None] | None = None,
        note: Callable[[str], None] = lambda text: None,
    ):
        self.index = Path(data_dir) / INDEX_FILE
        self.stores = stores
        self.on_target = on_target
        self.note = note

    def _name(self, storage_id: str) -> str:
        return self.stores[storage_id].access.storage.name

    # The list ----------------------------------------------------------------------------
    def backups(self) -> dict[str, ExternalBackup]:
        """The backups by name, without the ones that wait for their deletion."""
        deleted = self._read()["deleted"]
        return {name: backup for name, backup in self._all().items() if name not in deleted}

    def deleted(self) -> dict[str, tuple[ExternalBackup, str]]:
        """The backups that the user deleted and can still get back, with the time of the deletion."""
        found = self._all()
        return {name: (found[name], since) for name, since in self._read()["deleted"].items() if name in found}

    def _all(self) -> dict[str, ExternalBackup]:
        copies: dict[str, list[tuple[str, dict]]] = {}
        listed = self._read()["storages"]
        for storage_id in self.stores:
            for name, copy in listed.get(storage_id, {}).items():
                copies.setdefault(name, []).append((storage_id, copy))
        return {
            name: ExternalBackup(
                name,
                found[0][1]["manifest"],
                max(copy["size"] for _storage_id, copy in found),
                tuple((storage_id, copy["snapshot"]) for storage_id, copy in found),
            )
            for name, found in copies.items()
        }

    def refresh(self, storage_id: str) -> None:
        """Read the list of the backups again from the storage."""
        snapshots = self.stores[storage_id].snapshots()
        index = self._read()
        index["storages"][storage_id] = dict(filter(None, map(_listed, snapshots)))
        self._write(index)

    def refresh_reachable(self) -> None:
        """Read the list again from each storage that answers. The others keep the list that the project has."""
        for storage_id in self.stores:
            self._refreshed(storage_id)

    def _refreshed(self, storage_id: str) -> bool:
        try:
            self.refresh(storage_id)
        except ExternalError as exc:
            self.note(f"vpsmith: {exc}\n")
            return False
        return True

    def _read(self) -> dict:
        try:
            raw = json.loads(self.index.read_text(encoding="utf-8"))
            return {"storages": dict(raw["storages"]), "deleted": dict(raw["deleted"])}
        except (OSError, ValueError, KeyError, TypeError):  # the list is only a copy: `refresh` makes it again
            return {"storages": {}, "deleted": {}}

    def _write(self, index: dict) -> None:
        write_durably(self.index, json.dumps(index, sort_keys=True, separators=(",", ":")).encode())

    def archive_command(self, name: str) -> tuple[list[str], dict[str, str | None]]:
        storage_id, snapshot_id = self._all()[name].copies[0]
        return self.stores[storage_id].archive_command(snapshot_id)

    # Create ------------------------------------------------------------------------------
    def prepare(self, source: Source, storage_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Copy the data while the package runs. Give the storages that took it: only they get the backup."""
        ready = []
        # restic skips a missing path without an error. A backup without the data of a lost disk must never count.
        look = _step("Look for the data", ["ls", "-d", "--", *source.paths])
        for storage_id in storage_ids:
            name = self._name(storage_id)
            self.note(f"vpsmith: copying the changes of {source.package_id} to {name}, it still runs\n")
            copy = _step(f"Copy the data to {name}", source.backup([DRAFT]), ok=(0, INCOMPLETE))
            unlock = _step("Release old locks", ["restic", "unlock", "--quiet"])
            if self._reachable(storage_id) and self._attempt(storage_id, [_reach(name), look, unlock, copy]):
                ready.append(storage_id)
        return tuple(ready)

    def _reachable(self, storage_id: str) -> bool:
        """Ask from this machine first: with a wrong key or a used up limit, restic tries again for 15 minutes."""
        try:
            self.stores[storage_id].check_access()
        except ExternalError as exc:
            self.note(f"vpsmith: {exc}\n")
            return False
        return True

    def create(self, source: Source, name: str, manifest: dict, ready: tuple[str, ...]) -> bool:
        """Make the complete backup in each of the storages. Give `True` if at least one of them has it."""
        encoded = base64.urlsafe_b64encode(json.dumps(manifest, sort_keys=True).encode()).decode()
        tags = [DRAFT, NAME_TAG + name, MANIFEST_TAG + encoded]
        done = []
        for storage_id in ready:
            label = self._name(storage_id)
            steps = [
                _step(f"Copy the last changes to {label}", source.backup(tags)),
                _step(
                    f"Complete the backup at {label}",
                    ["restic", "tag", "--quiet", "--tag", NAME_TAG + name, "--remove", DRAFT],
                ),
            ]
            if self._attempt(storage_id, steps):
                done.append(storage_id)
        for storage_id in done:
            self._refreshed(storage_id)
        return name in self._all()  # only a backup that a storage lists is there

    def tidy(self, package_id: str, expired: dict[str, set[str]], touched: tuple[str, ...]) -> None:
        """Delete the drafts of the package and the expired backups of each storage.

        A failure only leaves them for the next time. `touched` has the storages that can have a draft.
        """
        drafts = ["restic", "forget", "--quiet", "--host", package_id, "--tag", DRAFT, "--unsafe-allow-remove-all"]
        listed = self._read()["storages"]
        for storage_id, names in expired.items():
            old = [copy["snapshot"] for name, copy in listed.get(storage_id, {}).items() if name in names]
            if not old and storage_id not in touched:
                continue
            steps = [
                _step("Delete the intermediate copies", drafts),
                *(_step("Delete an old backup", ["restic", "forget", "--quiet", item]) for item in old),
                _step("Free the space of deleted data", ["restic", "prune", "--quiet"]),
            ]
            if self._attempt(storage_id, steps):
                self._drop(storage_id, names)

    # Restore and delete ------------------------------------------------------------------
    def check(self, name: str) -> tuple[str, str]:
        """The first copy that its storage can give now. Studio asks before it stops the package."""
        backup, problems = self._all()[name], []
        for storage_id, snapshot_id in backup.copies:
            try:
                self.stores[storage_id].check_access()
                look = _step("Look for the backup", ["restic", "cat", "snapshot", snapshot_id])
                self._do(storage_id, [_reach(self._name(storage_id)), look])
                return storage_id, snapshot_id
            except ExternalError as exc:
                problems.append(str(exc))
        raise ExternalError(" ".join(problems))

    def restore(self, copy: tuple[str, str], paths: tuple[str, ...]) -> None:
        """Bring the paths on the target back to the state of a copy (`check`). Files that did not change stay."""
        storage_id, snapshot_id = copy
        includes = [part for path in paths for part in ("--include", _literal(path))]
        argv = ["restic", "restore", snapshot_id, "--quiet", "--target", "/", *includes, "--delete"]
        self._do(storage_id, [_step("Bring back the data", argv)])

    def delete(self, name: str, keep_days: int) -> None:
        """Delete a backup at once, or let it wait for `keep_days` so that the user can get it back."""
        if keep_days:
            index = self._read()
            index["deleted"][name] = datetime.now(UTC).isoformat(timespec="seconds")
            self._write(index)
            return
        for storage_id, snapshot_id in self._all()[name].copies:
            self.stores[storage_id].forget([snapshot_id])
            self._drop(storage_id, {name})

    def undelete(self, name: str) -> None:
        index = self._read()
        index["deleted"].pop(name, None)
        self._write(index)

    def overdue(self, keep_days: int) -> set[str]:
        """The deleted backups whose time is over."""
        limit = datetime.now(UTC) - timedelta(days=keep_days)
        return {name for name, since in self._read()["deleted"].items() if datetime.fromisoformat(since) <= limit}

    def _drop(self, storage_id: str, names: set[str]) -> None:
        index = self._read()
        listed = index["storages"].get(storage_id, {})
        index["storages"][storage_id] = {name: copy for name, copy in listed.items() if name not in names}
        left = {name for copies in index["storages"].values() for name in copies}
        index["deleted"] = {name: since for name, since in index["deleted"].items() if name in left}
        self._write(index)

    # The target --------------------------------------------------------------------------
    def _attempt(self, storage_id: str, steps: list[dict]) -> bool:
        """Do the steps on the target. A failure is a note, because another storage can still have the backup."""
        try:
            self._do(storage_id, steps)
        except ExternalError as exc:
            self.note(f"vpsmith: {exc}\n")
            return False
        return True

    def _do(self, storage_id: str, steps: list[dict]) -> None:
        access = self.stores[storage_id].access
        values = {
            "vpsmith_external_repository": access.repository,
            "vpsmith_external_steps": [json.dumps(step) for step in steps],
        }
        keys = {
            "vpsmith_external_key_id": access.key_id,
            "vpsmith_external_key": access.key,
            "vpsmith_external_password": access.password,
        }
        try:
            self.on_target(values, keys)
        except ExternalError as exc:
            raise access.error(str(exc)) from exc


def _step(label: str, argv: list[str], ok: tuple[int, ...] = (0,)) -> dict:
    return {"label": label, "argv": argv, "ok": list(ok)}


def _reach(name: str) -> dict:
    """The target can have no way to the storage although this machine has one."""
    return _step(f"Reach {name}", ["timeout", "120", "restic", "cat", "config", "--quiet"])


def _literal(path: str) -> str:
    """The path as a pattern of restic that matches only this path."""
    return "".join(f"\\{character}" if character in "\\*?[]" else character for character in path)


def _listed(snapshot: dict) -> tuple[str, dict] | None:
    """The name and the copy of a complete backup, or None for a different snapshot."""
    tags = snapshot.get("tags") or []
    name, encoded = _tag_value(tags, NAME_TAG), _tag_value(tags, MANIFEST_TAG)
    if DRAFT in tags or not name:
        return None
    try:
        manifest = json.loads(base64.urlsafe_b64decode(encoded))
    except (binascii.Error, ValueError):
        return None
    size = (snapshot.get("summary") or {}).get("total_bytes_processed", 0)
    return name, {"snapshot": snapshot["id"], "size": size, "manifest": manifest}


def _tag_value(tags: list[str], prefix: str) -> str:
    return next((tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix)), "")
