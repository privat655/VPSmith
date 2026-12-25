import json
import os
import shutil
import sys

from vpsmith.platform.tools import LINE_LIMIT, ProcessOptions, run

PLAY = """
- name: A changed configuration, then a failing task with a large output
  hosts: all
  gather_facts: false
  tasks:
    - name: Template the service configuration
      ansible.builtin.copy:
        content: "new configuration\\n"
        dest: "{{ config }}"
      notify: Restart the service
    - name: Fail with a large output, as a failed image build or package install does
      ansible.builtin.command:
        argv: ["{{ ansible_python_interpreter }}", "-c", "print('x' * 40000); raise SystemExit(1)"]
  handlers:
    - name: Restart the service
      ansible.builtin.file:
        path: "{{ restarted }}"
        state: touch
"""


def test_a_failed_task_with_a_large_output_keeps_its_cause_and_its_forced_handler(tmp_path):
    # Without -v, Ansible prints the failed result, stdout and stdout_lines included, as one line.
    assert shutil.which("ansible-playbook"), "integration test requires ansible-playbook"
    (tmp_path / "play.yml").write_text(PLAY, encoding="utf-8")
    (tmp_path / "ansible.cfg").write_text("", encoding="utf-8")
    env = {name: None for name in os.environ if name.startswith("ANSIBLE_") and name != "ANSIBLE_COLLECTIONS_PATH"}
    env.update(ANSIBLE_CONFIG=str(tmp_path / "ansible.cfg"), ANSIBLE_LOCAL_TEMP=str(tmp_path / "tmp"))
    config, restarted = tmp_path / "service.conf", tmp_path / "restarted"
    variables = {"config": str(config), "restarted": str(restarted), "ansible_python_interpreter": sys.executable}
    lines = []

    completed = run(
        [
            "ansible-playbook",
            "--force-handlers",
            "-i",
            "localhost,",
            "-c",
            "local",
            "-e",
            json.dumps(variables),
            "play.yml",
        ],
        options=ProcessOptions(cwd=tmp_path, env=env),
        output_callback=lines.append,
    )

    assert completed.returncode == 2
    assert config.read_text() == "new configuration\n"
    assert restarted.exists()  # the forced handler ran before the run ended, so under the target lock
    failure = next(line for line in lines if line.startswith("fatal:"))
    assert len(failure.encode()) > LINE_LIMIT and '"rc": 1' in failure
