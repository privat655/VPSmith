import os
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

OUTPUT_LIMIT = 1024 * 1024
MAX_OUTPUT_LINES = 4096
LINE_LIMIT = 64 * 1024
# Lines are read whole up to this size, so redaction sees every secret before ``shorten`` cuts a line.
LINE_READ_LIMIT = 16 * 1024 * 1024
TRUNCATED_OUTPUT = "[Earlier output omitted; see the operation log.]\n"
OMITTED_LINE = "[Output line over 16 MiB omitted.]\n"
KILL_AFTER = 10  # seconds a cancelled command gets between SIGTERM and SIGKILL


def step(name: str) -> str:
    """The output line that starts a step of a run. The live view and the result page read it."""
    return f"vpsmith: step {name}\n"


class OutputError(RuntimeError):
    """A safe diagnostic without rejected subprocess output or secret values."""


class Cancelled(RuntimeError):
    """The administrator cancelled the running target operation."""


class Cancellation:
    """Stops the streamed commands of one target operation, now and in all of its remaining steps.

    ``run`` registers every streamed process of the thread it is bound to (``cancellable``), so a
    command that hangs without output is reached as well.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._processes: list[subprocess.Popen] = []
        self.requested = False

    def cancel(self) -> None:
        with self._lock:
            self.requested = True
        self._signal(signal.SIGTERM)
        escalation = threading.Timer(KILL_AFTER, self._signal, (signal.SIGKILL,))
        escalation.daemon = True
        escalation.start()

    def raise_if_requested(self) -> None:
        if self.requested:
            raise Cancelled("Cancelled by the administrator.")

    def _adopt(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.append(process)
            requested = self.requested
        if requested:  # cancelled between the start check and the start
            self._signal(signal.SIGTERM)

    def _release(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.remove(process)

    def _signal(self, signum: int) -> None:
        with self._lock:
            processes = tuple(self._processes)
        for process in processes:
            if process.returncode is None:  # a reaped leader's process group id may be reused
                _kill_group(process, signum)


_bound = threading.local()


@contextmanager
def cancellable(cancellation: Cancellation):
    """Bind ``cancellation`` to the streamed commands the current thread runs."""
    _bound.cancellation = cancellation
    try:
        yield
    finally:
        _bound.cancellation = None


def _bound_cancellation() -> Cancellation:
    """Give the `Cancellation` that `cancellable` binds to this thread. If there is none, give a new one."""
    cancellation = getattr(_bound, "cancellation", None)
    return Cancellation() if cancellation is None else cancellation


@contextmanager
def stream(argv: Sequence[str | os.PathLike[str]], *, env: dict[str, str | None] | None = None):
    """A command's binary stdout, read once and never held as a whole.

    A reader that leaves early (for example after the first archive member) stops the command;
    a command whose whole output was read must succeed, otherwise ``OSError`` follows.
    """
    command = [os.fspath(part) for part in argv]
    process_env = ProcessOptions(env=env).process_env()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=process_env)
    complete = False
    try:
        yield process.stdout
        complete = not process.stdout.read(1)
    finally:
        if not complete:
            process.kill()
        process.stdout.close()
        returncode = process.wait()
    if complete and returncode:
        raise OSError(f"{command[0]} failed with exit code {returncode}")


def chunks(argv: Sequence[str | os.PathLike[str]], env: dict[str, str | None] | None = None):
    """The output of a command in pieces. If the command fails, the last read raises, so no part looks complete."""
    with stream(argv, env=env) as output:
        yield from iter(lambda: output.read(1024 * 1024), b"")


class OutputBuffer:
    """A byte-bounded tail, with absolute line offsets for live replay."""

    def __init__(self):
        self.lines = deque()
        self.size = self.start = 0
        self.truncated = False

    def append(self, text):
        if not text:
            return
        encoded = text.encode("utf-8")
        if len(encoded) > OUTPUT_LIMIT:
            text = encoded[-OUTPUT_LIMIT:].decode("utf-8", errors="ignore")
            self.truncated = True
        self.lines.append(text)
        self.size += len(text.encode("utf-8"))
        while self.size > OUTPUT_LIMIT or len(self.lines) > MAX_OUTPUT_LINES:
            self.size -= len(self.lines.popleft().encode("utf-8"))
            self.start += 1
            self.truncated = True

    def text(self):
        return (TRUNCATED_OUTPUT if self.truncated else "") + "".join(self.lines)


def shorten(line: str) -> str:
    """A line over 64 KiB keeps its first and last 16 KiB for display.

    Ansible prints a failed task's whole result as one line: its start names command and message, its
    end holds the last output lines. Shorten only redacted text, so a cut never leaves part of a secret.
    """
    encoded = line.encode("utf-8")
    if len(encoded) <= LINE_LIMIT:
        return line
    keep = LINE_LIMIT // 4
    head = encoded[:keep].decode("utf-8", errors="ignore")
    tail = encoded[-keep:].decode("utf-8", errors="ignore")
    return f"{head} [... {len(encoded) - 2 * keep} bytes omitted ...] {tail}"


@dataclass(frozen=True, slots=True)
class ProcessOptions:
    """The directory, the environment and the input text of a command that `run` starts.

    A `None` value in `env` removes the variable from the copy of `os.environ` that the process gets.
    """

    cwd: Path | None = None
    env: dict[str, str | None] | None = None
    input_text: str | None = None

    @property
    def directory(self) -> str | None:
        return None if self.cwd is None else os.fspath(self.cwd)

    def process_env(self) -> dict[str, str] | None:
        if self.env is None:
            return None
        return {key: value for key, value in {**os.environ, **self.env}.items() if value is not None}


_NO_OPTIONS = ProcessOptions()


def run(
    argv: Sequence[str | os.PathLike[str]],
    *,
    options: ProcessOptions = _NO_OPTIONS,
    output_callback: Callable[[str], None] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Start a command. Return its result when it stops.

    With `output_callback`, the callback gets each output line.
    The bound `Cancellation` can stop only a command with a callback.
    Without a callback, `timeout` gives a deadline to a short command.
    """
    command = [os.fspath(part) for part in argv]
    if not command:
        raise ValueError("process argv must not be empty")
    if output_callback is not None:
        return _run_streamed(command, options, output_callback)
    if timeout is not None:
        return _run_bounded(command, options, timeout)
    return _run_captured(command, options)


def _run_captured(argv: list[str], options: ProcessOptions) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=options.directory,
        env=options.process_env(),
        input=options.input_text,
        text=True,
        capture_output=True,
        check=False,
    )


def _run_bounded(argv: list[str], options: ProcessOptions, timeout: float) -> subprocess.CompletedProcess[str]:
    """At the deadline, SIGKILL stops the process group of the command. This also stops the remote helpers of Git."""
    process = subprocess.Popen(
        argv,
        cwd=options.directory,
        env=options.process_env(),
        text=True,
        stdin=None if options.input_text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(options.input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(process, signal.SIGKILL)
        process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout=stdout, stderr=stderr)


def _run_streamed(
    argv: list[str], options: ProcessOptions, output_callback: Callable[[str], None]
) -> subprocess.CompletedProcess[str]:
    process_env = options.process_env()
    if options.input_text is not None:
        raise ValueError("streaming processes do not accept input_text")
    cancellation = _bound_cancellation()
    cancellation.raise_if_requested()
    process = subprocess.Popen(
        argv,
        cwd=options.directory,
        env=process_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=1,
        encoding="utf-8",
        start_new_session=True,
    )
    cancellation._adopt(process)
    try:
        output = _read_output(process.stdout, output_callback)
        returncode = process.wait()
        # After a cancellation, a command that stops with success keeps its result. The next command does not start.
        if returncode:
            cancellation.raise_if_requested()
        return subprocess.CompletedProcess(argv, returncode, stdout=output.text(), stderr="")
    except UnicodeDecodeError:
        _stop(process)
        raise OutputError("subprocess output is not valid UTF-8") from None
    except BaseException:
        _stop(process)
        raise
    finally:
        process.stdout.close()
        cancellation._release(process)


def _read_output(stdout: TextIO, output_callback: Callable[[str], None]) -> OutputBuffer:
    """Give each output line to the callback. Return the last lines in an `OutputBuffer`."""
    output = OutputBuffer()
    while line := stdout.readline(LINE_READ_LIMIT + 1):
        if len(line) > LINE_READ_LIMIT:  # read the rest of the line, but do not keep it
            rest = line
            while rest and not rest.endswith("\n"):
                rest = stdout.readline(LINE_READ_LIMIT)
            line = OMITTED_LINE
        output.append(line)
        output_callback(line)
    return output


def _stop(process: subprocess.Popen) -> None:
    """Send SIGTERM to the process group. After the leader stops, or after 5 seconds, send SIGKILL to the group."""
    _kill_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    finally:
        _kill_group(process, signal.SIGKILL)
        process.wait()


def _kill_group(process: subprocess.Popen, signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass
