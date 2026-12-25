import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

# The target steps a run takes; only these become steps of the run they ran in.
STEPS = frozenset(
    {"apply", "validate", "remove", "start", "stop", "restart", "logs", "backup", "export-secrets", "bootstrap"}
)
LAST_ENTRY_WINDOW = 256 * 1024  # bytes at the end of the history that hold its newest entry


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    operation_id: str
    operation: str
    package_id: str
    package_version: str
    status: str
    exit_code: int | None
    log_path: str
    error: str | None = None
    started_at: str | None = None
    duration_seconds: float | None = None


@contextmanager
def open_log(data_dir: Path, operation_id: str):
    logs_dir = Path(data_dir) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / f"{operation_id}.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        try:
            yield handle
        finally:
            handle.flush()
            os.fsync(handle.fileno())


def write_log(data_dir: Path, operation_id: str, text: str) -> Path:
    with open_log(data_dir, operation_id) as handle:
        handle.write(text)
    return Path(data_dir) / "logs" / f"{operation_id}.log"


def read_history(data_dir: Path) -> list[dict]:
    """All recorded operations, oldest first; an unreadable line is skipped."""
    path = Path(data_dir) / "history" / "operations.jsonl"
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def last_entry(data_dir: Path) -> dict | None:
    """The newest recorded operation, read from the end of the history only: every page shows it."""
    path = Path(data_dir) / "history" / "operations.jsonl"
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - LAST_ENTRY_WINDOW))
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):  # the first line may start mid-entry; an unreadable one is skipped
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def runs(entries: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Each entry with the target steps its run took, oldest first.

    Runs are serialized, and an entry is written when it finishes: a run's steps come before its own entry and
    started no earlier than it did. A Studio action written meanwhile is no step and stays an entry of its own.
    """
    rows: list[tuple[dict, list[dict]]] = []
    for entry in entries:
        start, steps, index = _started(entry), [], len(rows)
        while start is not None and index:
            begun = _started(rows[index - 1][0])
            if begun is None or begun < start:
                break
            index -= 1
            candidate, taken = rows[index]
            if candidate.get("operation") in STEPS and not taken:
                steps.insert(0, rows.pop(index)[0])
        rows.append((entry, steps))
    return rows


def _started(entry: dict) -> datetime | None:
    try:
        moment = datetime.fromisoformat(entry.get("started_at") or "")
    except (TypeError, ValueError):
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def record_action(
    data_dir: Path, operation: str, text: str, *, package: tuple[str, str] = ("project", "unknown")
) -> Path:
    """Record a Studio task that does nothing on the target (a release, a new target...) with a log of the changes.

    `package` is the id and the version of the package of the task.
    """
    package_id, version = package
    operation_id, started_at = uuid.uuid4().hex, datetime.now(UTC).isoformat()
    log = write_log(data_dir, operation_id, text)
    return append_history(
        data_dir,
        HistoryEntry(
            operation_id,
            operation,
            package_id,
            version,
            "success",
            None,
            f"logs/{log.name}",
            started_at=started_at,
            duration_seconds=0.0,
        ),
    )


def append_history(data_dir: Path, entry: HistoryEntry) -> Path:
    history_dir = Path(data_dir) / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    path = history_dir / "operations.jsonl"
    payload = asdict(entry)
    payload["finished_at"] = datetime.now(UTC).isoformat()
    line = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return path
