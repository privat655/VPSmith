import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from .files import write_durably

# The target steps a run takes; only these become steps of the run they ran in.
STEPS = frozenset(
    {"apply", "validate", "remove", "start", "stop", "restart", "logs", "backup", "export-secrets", "bootstrap"}
)
READING = frozenset({"bootstrap", "export-secrets", "logs"})  # these change nothing on the server
LAST_ENTRY_WINDOW = 256 * 1024  # bytes at the end of the history that hold its newest entry
RUNNING = Path("history") / "running.json"  # the operation that runs now; it stays only if Studio dies meanwhile
INTERRUPTED = "Studio ended during this operation. The server can be partly changed and the service can be stopped."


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


def mark_running(data_dir: Path, entry: HistoryEntry) -> None:
    path = Path(data_dir) / RUNNING
    path.parent.mkdir(parents=True, exist_ok=True)
    write_durably(path, json.dumps(asdict(entry)).encode())


def clear_running(data_dir: Path) -> None:
    (Path(data_dir) / RUNNING).unlink(missing_ok=True)


def close_interrupted(data_dir: Path) -> None:
    """Record the operation that a dead Studio left behind as failed, with a failed check of each package it touched.

    Its last check says nothing any more: the operation can have stopped the service. The overview asks for a new one.
    """
    entry = _running(data_dir)
    if entry is not None:
        failed = replace(entry, status="failed", error=INTERRUPTED)
        append_history(data_dir, failed)
        for package_id, version in _touched(data_dir, entry).items():
            append_history(
                data_dir, replace(failed, operation="validate", package_id=package_id, package_version=version)
            )
    clear_running(data_dir)


def _running(data_dir: Path) -> HistoryEntry | None:
    """The operation of the marker, or None if there is no marker or a dead Studio cut it short."""
    try:
        return HistoryEntry(**json.loads((Path(data_dir) / RUNNING).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def _touched(data_dir: Path, entry: HistoryEntry) -> dict[str, str]:
    """The packages that the operation left stopped, and its own package if it changes the server: id and version."""
    begun = _started(asdict(entry))
    last = {step.get("package_id"): step for step in read_history(data_dir) if _not_before(step, begun)}
    touched = {step["package_id"]: step["package_version"] for step in last.values() if step["operation"] == "stop"}
    if entry.package_id != "project" and entry.operation not in READING:
        touched[entry.package_id] = entry.package_version
    return touched


def _not_before(step: dict, begun: datetime | None) -> bool:
    started = _started(step)
    return None not in (begun, started) and started >= begun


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
