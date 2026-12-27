import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vpsmith.platform import tools
from vpsmith.platform.operations import OperationRegistry
from vpsmith.platform.tools import (
    LINE_LIMIT,
    OMITTED_LINE,
    OUTPUT_LIMIT,
    TRUNCATED_OUTPUT,
    Cancellation,
    Cancelled,
    OutputBuffer,
    ProcessOptions,
    cancellable,
    run,
    shorten,
    stream,
)


@pytest.mark.parametrize("failure", ["encoding", "callback"])
def test_stream_failure_reaps_process_group_before_unlock(monkeypatch, failure):
    children, emitted = [], []
    popen = subprocess.Popen

    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    registry = OperationRegistry()

    def task(emit, _id):
        def output(line):
            emitted.append(line)
            if failure == "callback":
                raise OSError("synthetic output failure")
            emit(line)

        payload = "b'\\xff\\n'" if failure == "encoding" else "b'x\\n'"
        return run(
            [
                sys.executable,
                "-c",
                "import os,signal,subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c',"
                "'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)']); "
                "time.sleep(.1); print(child.pid,flush=True); time.sleep(.1); "
                f"os.write(1,{payload}); time.sleep(30)",
            ],
            output_callback=output,
        )

    try:
        operation = registry.start("synthetic output failure", task, session_id="test-session")
        with operation.condition:
            assert operation.condition.wait_for(lambda: operation.status != "running", timeout=10)
        assert operation.status == "failed"
        assert children[0].poll() is not None
        assert not registry.running()
        descendant = int(emitted[0])
        status = Path(f"/proc/{descendant}/stat")

        def stopped():  # gone, or an orphan zombie the host init process reaps (it may vanish while read)
            try:
                return status.read_text().split()[2] == "Z"
            except (FileNotFoundError, ProcessLookupError):
                return True

        for _ in range(100):
            if stopped():
                break
            time.sleep(0.01)
        else:
            pytest.fail("owned descendant is still running")
    finally:
        for child in children:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)


def test_stream_capture_and_operation_replay_are_byte_bounded():
    registry = OperationRegistry()
    seen = 0

    def task(emit, _id):
        def output(line):
            nonlocal seen
            seen += len(line.encode())
            emit(line)

        completed = run(
            [sys.executable, "-c", "import sys; sys.stdout.write(('x'*1023+'\\n')*4096)"], output_callback=output
        )
        assert len(completed.stdout.encode()) <= OUTPUT_LIMIT + len(TRUNCATED_OUTPUT)
        assert completed.stdout.startswith(TRUNCATED_OUTPUT)
        return SimpleNamespace(status="success")

    operation = registry.start("synthetic large output", task, session_id="test-session")
    with operation.condition:
        assert operation.condition.wait_for(lambda: operation.status != "running", timeout=10)
    assert operation.status == "success"
    assert seen == 4 * 1024 * 1024
    assert operation.output.size <= OUTPUT_LIMIT
    events = list(registry.events(operation.id))
    assert events[0] == {"type": "line", "text": TRUNCATED_OUTPUT}
    assert sum(len(event.get("text", "").encode()) for event in events) <= OUTPUT_LIMIT + len(TRUNCATED_OUTPUT)
    assert events[-1]["status"] == "success"


def test_long_lines_reach_the_caller_whole_and_lines_beyond_the_read_limit_are_omitted(monkeypatch):
    monkeypatch.setattr(tools, "LINE_READ_LIMIT", 1000)
    lines = []
    script = "import sys; sys.stdout.write('a'*900 + '\\n' + 'b'*5000 + '\\n' + 'c'*3000); print(); print('end')"
    completed = run([sys.executable, "-c", script], output_callback=lines.append)
    assert completed.returncode == 0
    assert lines == ["a" * 900 + "\n", OMITTED_LINE, OMITTED_LINE, "end\n"]


def test_shorten_keeps_start_and_end_of_a_line_over_64_kib():
    assert shorten("short\n") == "short\n"
    assert shorten("x" * LINE_LIMIT) == "x" * LINE_LIMIT
    line = "fatal: start" + "x" * LINE_LIMIT + "last output\n"
    shown = shorten(line)
    assert shown.startswith("fatal: start") and shown.endswith("last output\n")
    assert f"[... {len(line) - LINE_LIMIT // 2} bytes omitted ...]" in shown
    assert len(shown.encode()) < LINE_LIMIT


def validate_with_secret(tmp_path, token, execute, output_callback=None):
    """The result of `validate` for a released Core package with the secret value `token`."""
    from dataclasses import replace

    from test_runner import TARGET, released_package, write_release

    from vpsmith.platform.manifest import SecretSpec
    from vpsmith.platform.runner import OperationContext, run_operation

    write_release(tmp_path, "core-test", "1.0.0")
    package = replace(released_package(tmp_path, "core-test", "1.0.0"), secrets=(SecretSpec("token", "user"),))
    context = OperationContext(
        tmp_path, TARGET, output_callback, secret_loader=lambda *a: {"token": token}, execute=execute
    )
    return run_operation(context, package, "validate")


def test_runner_redacts_a_long_failure_line_before_shortening_it(tmp_path):
    token = "synthetic-private-value"
    prefix = "fatal: [managed]: FAILED! => "
    # The secret straddles the point where shortening cuts the line's start.
    line = prefix + "x" * (LINE_LIMIT // 4 - len(prefix) - 9) + token + "y" * LINE_LIMIT + " last output\n"

    def execute(argv, *, output_callback, **kwargs):
        return run(
            [sys.executable, "-c", f"import sys; sys.stdout.write({line!r}); sys.exit(2)"],
            output_callback=output_callback,
        )

    shown = []
    result = validate_with_secret(tmp_path, token, execute, shown.append)
    live = "".join(shown)
    assert live.startswith(prefix) and live.endswith(" last output\n") and "bytes omitted" in live
    assert token[:6] not in live and token[-6:] not in live
    log = result.log_path.read_text()
    assert token not in log and len(log) > LINE_LIMIT  # the log keeps the whole redacted line
    assert result.status == "failed" and result.exit_code == 2


def test_runner_keeps_full_redacted_log_without_full_output_capture(tmp_path):
    token = "synthetic-private-value"

    def execute(argv, *, output_callback, **kwargs):
        return run(
            [
                sys.executable,
                "-c",
                f"import sys; print({token!r}); sys.stdout.write(('x'*1023+'\\n')*2048); print('last line')",
            ],
            output_callback=output_callback,
        )

    result = validate_with_secret(tmp_path, token, execute)
    log = result.log_path.read_text()
    assert len(log) > OUTPUT_LIMIT
    assert token not in log
    assert "[REDACTED]" in log and "last line" in log
    assert result.status == "failed" and result.error == "package emitted secret output"


def test_output_buffer_bounds_empty_short_and_multibyte_chunks():
    output = OutputBuffer()
    for _ in range(10000):
        output.append("")
        output.append("\n")
    assert len(output.lines) <= 4096
    assert output.size <= OUTPUT_LIMIT and output.truncated
    output.append("\u03bb" * OUTPUT_LIMIT)
    assert output.size <= OUTPUT_LIMIT
    assert len(output.text().encode()) <= OUTPUT_LIMIT + len(TRUNCATED_OUTPUT)


def test_cancel_stops_a_silent_command_and_refuses_the_remaining_steps():
    cancellation, lines = Cancellation(), []

    def cancel_after_first_line(line):
        lines.append(line)
        cancellation.cancel()

    with cancellable(cancellation):
        with pytest.raises(Cancelled):
            run(
                [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
                output_callback=cancel_after_first_line,
            )
        with pytest.raises(Cancelled):
            run([sys.executable, "-c", "print('never')"], output_callback=lines.append)
    assert lines == ["ready\n"]
    # Unbound threads and later operations are unaffected.
    assert run([sys.executable, "-c", "print('next')"], output_callback=lines.append).returncode == 0


def test_bounded_run_returns_output_and_ends_the_whole_process_group_on_its_deadline(tmp_path):
    echo_upper = "import sys; print(sys.stdin.read().upper())"
    echoed = run([sys.executable, "-c", echo_upper], options=ProcessOptions(input_text="abc"), timeout=10)
    assert (echoed.returncode, echoed.stdout, echoed.stderr) == (0, "ABC\n", "")
    marker = tmp_path / "helper.pid"
    # Like git and its remote helper: a child that inherits the output pipe outlives a killed parent.
    script = (
        "import subprocess, time\n"
        "helper = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(marker)!r}, 'w').write(str(helper.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-c", script], timeout=1)
    assert marker.is_file()
    assert time.monotonic() - started < 10  # the helper held the pipe: only a group kill ends it this soon


def test_stream_stops_a_reader_that_leaves_early_and_reports_failed_commands():
    with stream([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 10_000_000)"]) as data:
        assert data.read(4) == b"xxxx"
    with pytest.raises(OSError, match="exit code 3"), stream([sys.executable, "-c", "raise SystemExit(3)"]) as data:
        assert data.read() == b""


@pytest.mark.parametrize(
    "failure",
    [
        'fatal: [managed]: FAILED! => {"censored": "the output has been hidden", "changed": false}\n',
        'fatal: [managed]: FAILED! => {\n    "assertion": "x",\n    "msg": "set a longer password"\n}\n',
    ],
)
def test_runner_shows_the_message_of_a_failed_task_when_the_failure_line_has_none(tmp_path, failure):
    lines = "[ERROR]: Task failed: Action failed: set a longer password\n" + failure + "PLAY RECAP ****\n"
    assert _validate_with_output(tmp_path, lines) == "set a longer password"


@pytest.mark.parametrize(
    ("task", "result", "shown"),
    [
        ("TASK [Check the login] ***", '"msg": "", "rc": 0, "stderr": "", "stdout": "200"', "Check the login: 200"),
        ("TASK [Check the login] ***", '"msg": "", "rc": 1, "stderr": "", "stdout": ""', "Check the login"),
        (
            "RUNNING HANDLER [Pull the image] ***",
            '"msg": "non-zero return code", "rc": 125, "stderr": "Trying ...\\nmanifest unknown", "stdout": ""',
            "Pull the image: manifest unknown",
        ),
    ],
)
def test_runner_names_the_task_when_its_failure_has_no_message(tmp_path, task, result, shown):
    failure = f'failed: [managed] (item=x) => {{"changed": false, {result}}}\n'
    lines = f"{task}\n[ERROR]: Task failed: Action failed.\n{failure}PLAY RECAP ****\n"
    assert _validate_with_output(tmp_path, lines) == shown


def _validate_with_output(tmp_path, lines):
    def execute(argv, *, output_callback, **kwargs):
        return run(
            [sys.executable, "-c", f"import sys; sys.stdout.write({lines!r}); sys.exit(2)"],
            output_callback=output_callback,
        )

    return validate_with_secret(tmp_path, "synthetic-private-value", execute).error
