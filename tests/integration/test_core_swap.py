import shutil
import sys
from pathlib import Path

import yaml

from vpsmith.platform.ansible import AnsibleTarget, PlaybookContext, run_playbook


def test_core_swap_fstab_tasks_replace_and_remove_only_the_managed_entry(tmp_path):
    assert shutil.which("ansible-playbook"), "integration test requires ansible-playbook"
    source = Path(__file__).parents[2] / "packages-examples/core-ubuntu26-podman/ansible/apply.yml"
    play = yaml.safe_load(source.read_text())[0]
    swap = next(task["block"] for task in play["tasks"] if task["name"] == "Configure swap")
    tasks = [task for task in swap if task.get("ansible.builtin.lineinfile", {}).get("path") == "/etc/fstab"]
    assert len(tasks) == 2
    fstab = tmp_path / "fstab"
    unrelated = "/dev/root / ext4 defaults 0 1\n/swapfile-other none swap sw 0 0\n"
    fstab.write_text(unrelated + "/swapfile\tnone\tswap\tsw,pri=10\t0\t0\n")
    for task in tasks:
        task["ansible.builtin.lineinfile"]["path"] = str(fstab)
    probe = tmp_path / "fstab.yml"
    probe.write_text(yaml.safe_dump([dict(hosts="managed", gather_facts=False, tasks=tasks)]))

    # Execute the actual package tasks against a temporary file, never the controller's /etc/fstab.
    for setting, expected in (("auto", unrelated + "/swapfile none swap sw 0 0\n"), ("none", unrelated)):
        for attempt in range(2):
            result = run_playbook(
                PlaybookContext(tmp_path / "project", AnsibleTarget("127.0.0.1", "unused")),
                probe,
                inputs={
                    "ansible_connection": "local",
                    "ansible_python_interpreter": sys.executable,
                    "core_swap": setting,
                },
            )
            assert result.returncode == 0, result.stdout
            assert fstab.read_text() == expected
            if attempt:
                assert "changed=0" in result.stdout
