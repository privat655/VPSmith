"""The copies of the sealed project file in the external storages.

The record of the copies is beside the safety points, not in the project: a copy comes after the seal.
"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from .external import ExternalError, ExternalStore, storage_accesses
from .files import write_durably
from .secrets import SecretsError
from .state import StateError, load_state

COPIES_FILE = "project-copies.json"


def read_copies(backups: Path) -> dict[str, dict]:
    """For each external storage: the time `at` of the last copy, its `digest`, and the `error` of a later attempt."""
    try:
        raw = json.loads((Path(backups) / COPIES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def copy_project_file(workspace: Path, project_file: Path, backups: Path) -> None:
    """Copy the sealed project file to each storage that the settings select, if the project changed since then.

    A failure never stops the caller: the project is safe on this machine, and the pages show the error.
    """
    try:
        _copy_changes(workspace, project_file, backups)
    except (StateError, SecretsError, OSError):
        return


def _copy_changes(workspace: Path, project_file: Path, backups: Path) -> None:
    state = load_state(workspace)
    if not state.storage.project_file:
        return
    accesses = storage_accesses(workspace, state.project_name, state.storage)
    copies, digest, changed = read_copies(backups), _digest(workspace), False
    for storage_id in state.storage.project_file:
        last = copies.get(storage_id, {})
        if last.get("digest") == digest and not last.get("error"):
            continue
        copies[storage_id], changed = _copy(ExternalStore(accesses[storage_id]), project_file, digest, last), True
    if changed:
        write_durably(Path(backups) / COPIES_FILE, json.dumps(copies, sort_keys=True).encode())


def _copy(store: ExternalStore, project_file: Path, digest: str, last: dict) -> dict:
    try:
        store.add_project_file(project_file)
    except ExternalError as exc:
        return {**last, "error": str(exc)}
    return {"at": datetime.now(UTC).isoformat(timespec="seconds"), "digest": digest}


def _digest(workspace: Path) -> str:
    """The digest of the names and the contents: each seal encrypts again, thus the sealed file always differs."""
    digest = hashlib.sha256()
    for path in sorted(path for path in workspace.rglob("*") if path.is_file() and not path.is_symlink()):
        with path.open("rb") as handle:
            digest.update(f"{path.relative_to(workspace)}\0".encode() + hashlib.file_digest(handle, "sha256").digest())
    return digest.hexdigest()
