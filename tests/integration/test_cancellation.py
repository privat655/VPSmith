"""The pinned Ansible owns its worker groups; cancelling Studio must stop their local task before unlock."""

import os
import shutil
import signal
import sys
import time
from pathlib import Path

import pytest
import yaml

from vpsmith.platform.ansible import AnsibleTarget, PlaybookContext, run_playbook
from vpsmith.platform.operations import OperationRegistry


def stopped(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


def wait_until(ready, seconds):
    """Wait at most `seconds` until `ready()` gives true."""
    deadline = time.monotonic() + seconds
    while not ready() and time.monotonic() < deadline:
        time.sleep(0.02)


def write_playbook(tmp_path, marker, later):
    """The playbook: a long local task that writes its process ID to `marker`, then a step that must not start."""
    task_script = tmp_path / "task.py"
    task_script.write_text(
        "import os,time\nfrom pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n"
    )
    playbook = tmp_path / "cancel.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                dict(
                    hosts="managed",
                    gather_facts=False,
                    tasks=[
                        {
                            "name": "Long local task",
                            "ansible.builtin.command": {"argv": [sys.executable, str(task_script)]},
                        },
                        {
                            "name": "Must not start",
                            "ansible.builtin.copy": {"dest": str(later), "content": "unexpected"},
                        },
                    ],
                )
            ]
        )
    )
    return playbook


@pytest.mark.parametrize("failure", ["cancel", "output"])
def test_real_ansible_task_stops_before_the_operation_unlocks(tmp_path, monkeypatch, failure):
    assert shutil.which("ansible-playbook"), "integration test requires ansible-playbook"
    monkeypatch.setenv("ANSIBLE_HOME", str(tmp_path / "ansible-home"))
    monkeypatch.setenv("ANSIBLE_REMOTE_TEMP", str(tmp_path / "remote-tmp"))
    marker = tmp_path / "task.pid"
    later = tmp_path / "later-step"
    playbook = write_playbook(tmp_path, marker, later)
    registry, lines = OperationRegistry(), []

    def task(emit, _id):
        def output(line):
            lines.append(line)
            if failure == "output" and "TASK [Long local task]" in line:
                wait_until(marker.exists, 15)
                assert marker.exists()
                raise OSError("synthetic output failure")
            emit(line)

        return run_playbook(
            PlaybookContext(tmp_path / "project", AnsibleTarget("127.0.0.1", "unused"), output_callback=output),
            playbook,
            inputs={"ansible_connection": "local", "ansible_python_interpreter": sys.executable},
        )

    operation = registry.start("real local Ansible", task, session_id="integration")
    pid = None
    try:
        wait_until(lambda: marker.exists() or operation.status != "running", 20)
        assert marker.exists(), "".join(lines)
        pid = int(marker.read_text())
        if failure == "cancel":
            assert not stopped(pid)
            registry.cancel(operation.id, session_id="integration")
        with operation.condition:
            assert operation.condition.wait_for(lambda: operation.status != "running", timeout=15)
        assert operation.status == "failed"
        assert not registry.running()
        assert stopped(pid), "Ansible task is still running after Studio released its target lock"
        assert not later.exists()
    finally:
        operation.cancellation.cancel()
        with operation.condition:
            operation.condition.wait_for(lambda: operation.status != "running", timeout=15)
        if pid is not None and not stopped(pid):
            os.kill(pid, signal.SIGKILL)
