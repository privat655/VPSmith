import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace

from .tools import TRUNCATED_OUTPUT, Cancellation, OutputBuffer, cancellable


class OperationStreamError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Shown:
    """What the pages show about an operation besides its kind."""

    steps: tuple[str, ...] = ()  # the names of the steps, in order (`tools.step`)
    package: str = ""  # the display name of its package
    version: str = ""
    area: str = "packages"  # the navigation area of its pages
    inputs: dict | None = None  # the inputs of an install, for a second try


NOTHING_SHOWN = Shown()


@dataclass(slots=True)
class StreamingOperation:
    id: str
    kind: str  # its name in the history, such as "apply"
    session_id: str
    shown: Shown = NOTHING_SHOWN
    output: OutputBuffer = field(default_factory=OutputBuffer)
    status: str = "pending"
    error: str | None = None
    result: object | None = None
    condition: threading.Condition = field(default_factory=threading.Condition)
    task: object | None = field(default=None, repr=False)
    started_at: float | None = None
    duration_seconds: float | None = None
    cancellation: Cancellation = field(default_factory=Cancellation, repr=False)

    @property
    def elapsed(self) -> int:
        """The seconds since the start."""
        return 0 if self.started_at is None else int(time.monotonic() - self.started_at)

    def events_after(self, offset: int) -> tuple[list[dict], int | None]:
        """The messages after line `offset`, and the line for the next call (`None` after the last message).

        While the status is `running` and there is no new output, wait for a change, but not more than 15 seconds.
        If the status is still `running` without new output, give a heartbeat.
        """
        with self.condition:
            if self._idle(offset):
                self.condition.wait(timeout=15)
                if self._idle(offset):
                    return [{"type": "heartbeat"}], offset
            events = [{"type": "line", "text": line} for line in self._lines_after(offset)]
            if self.status == "running":
                return events, self.output.start + len(self.output.lines)
            return [*events, {"type": "complete", "status": self.status, "error": self.error}], None

    def _idle(self, offset: int) -> bool:
        """`True` if the status is `running` and there is no output after line `offset`."""
        return offset == self.output.start + len(self.output.lines) and self.status == "running"

    def _lines_after(self, offset: int) -> list[str]:
        """The output after line `offset`. If the buffer removed lines before the client got them, a note comes first."""
        skipped = offset < self.output.start or (offset == 0 and self.output.truncated)
        lines = list(self.output.lines)[max(0, offset - self.output.start) :]
        return [TRUNCATED_OUTPUT, *lines] if skipped else lines


class OperationRegistry:
    """Owner of the single target-operation lock of a Studio process.

    ``start`` takes the lock in the requesting thread and the operation thread releases it
    when the task ends, so ``running()`` and the lock can never disagree. Platform functions
    (runner, lifecycle, backup) do not lock themselves; Studio reaches the target only here.
    """

    def __init__(self):
        self._operations: dict[str, StreamingOperation] = {}
        self._lock = threading.Lock()  # guards the operation table
        self._target = threading.Lock()  # held for the whole lifetime of one target operation

    def start(self, kind: str, task, *, session_id: str, shown: Shown = NOTHING_SHOWN) -> StreamingOperation:
        if not self._target.acquire(blocking=False):
            raise OperationStreamError("another target operation is already running")
        operation = StreamingOperation(uuid.uuid4().hex, kind, session_id, shown, task=task)
        try:
            with self._lock:
                completed = [key for key, item in self._operations.items() if item.status not in {"pending", "running"}]
                for key in completed[:-100]:
                    self._operations.pop(key, None)
                operation.status = "running"
                operation.started_at = time.monotonic()
                self._operations[operation.id] = operation
            threading.Thread(target=self._run, args=(operation,), name=f"vpsmith-stream-{operation.id}").start()
        except BaseException:
            self._target.release()
            raise
        return operation

    def clear(self) -> None:
        """Drop retained output and results when Studio closes or changes the project session."""
        if not self._target.acquire(blocking=False):
            raise OperationStreamError("cannot clear a running target operation")
        try:
            with self._lock:
                for operation in self._operations.values():
                    with operation.condition:
                        operation.output = OutputBuffer()
                        operation.result = operation.error = None
                self._operations.clear()
        finally:
            self._target.release()

    def get(self, operation_id: str) -> StreamingOperation:
        with self._lock:
            operation = self._operations.get(operation_id)
        if operation is None:
            raise OperationStreamError("operation not found")
        return operation

    def events(self, operation_id: str):
        operation = self.get(operation_id)
        offset = 0
        while offset is not None:
            events, offset = operation.events_after(offset)
            yield from events

    def running(self) -> bool:
        return self._target.locked()

    def cancel(self, operation: StreamingOperation) -> None:
        """Stop the running operation's commands; its remaining steps refuse to start (no target rollback)."""
        if operation.status != "running":
            raise OperationStreamError("operation is not running")
        operation.cancellation.cancel()

    def current(self):
        with self._lock:
            for item in self._operations.values():
                if item.status in {"pending", "running"}:
                    return item
        return None

    def _run(self, operation: StreamingOperation) -> None:
        def emit(line: str) -> None:
            with operation.condition:
                operation.output.append(line)
                operation.condition.notify_all()

        status, error = "failed", "target operation failed; inspect the operation log"
        result = SimpleNamespace(operation_id=operation.id, exit_code=None, partial=False)
        try:
            with cancellable(operation.cancellation):
                result = operation.task(emit, operation.id)
            status, error = getattr(result, "status", "success"), None
        except Exception:
            logging.getLogger(__name__).exception("Target operation %s failed", operation.id)
        finally:
            with self._lock, operation.condition:
                operation.task, operation.result, operation.error = None, result, error
                operation.status = status if status in {"success", "unsupported"} else "failed"
                operation.duration_seconds = round(time.monotonic() - (operation.started_at or time.monotonic()), 1)
                # Publish the result before allowing a session switch to clear it.
                self._target.release()
                operation.condition.notify_all()
