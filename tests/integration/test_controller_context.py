import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import PurePosixPath

import pytest
import yaml

from vpsmith.platform.ansible import AnsibleTarget, PlaybookContext, known_host_fingerprint, run_playbook
from vpsmith.platform.model import State, TargetState
from vpsmith.platform.state import load_state, save_state
from vpsmith.studio import create_app


@pytest.fixture(autouse=True)
def controller_environment(tmp_path, monkeypatch):
    for name in ("ansible-playbook", "ssh", "ssh-keygen"):
        assert shutil.which(name), f"integration test requires {name}"
    for name in tuple(os.environ):
        if name.startswith("ANSIBLE_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANSIBLE_REMOTE_TEMP", str(tmp_path / "target-tmp"))
    config = tmp_path / "ansible.cfg"
    config.write_text(
        "[defaults]\nhost_key_checking = False\n[inventory]\nenable_plugins = yaml\n"
        "[ssh_connection]\nssh_args = -o StrictHostKeyChecking=no\n"
    )
    monkeypatch.setenv("ANSIBLE_CONFIG", str(config))
    monkeypatch.setenv("ANSIBLE_HOST_KEY_CHECKING", "False")
    monkeypatch.setenv("ANSIBLE_SSH_HOST_KEY_CHECKING", "False")
    monkeypatch.setenv("ANSIBLE_INVENTORY_ENABLED", "yaml")


@pytest.mark.parametrize("directory", ["data", "data with spaces", "data 'single' and \"double\""])
def test_conflicting_controller_settings_cannot_weaken_ssh_or_skip_bootstrap(tmp_path, monkeypatch, directory):
    assert shutil.which("age"), "integration test requires age"
    recorded, real_ssh = tmp_path / "ssh-argv.json", shutil.which("ssh")
    guard_dir = tmp_path / "guard-bin"
    guard_dir.mkdir()
    guard = guard_dir / "ssh"
    guard.write_text(
        f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n"
        f"Path({str(recorded)!r}).write_text(json.dumps(sys.argv))\nraise SystemExit(255)\n"
    )
    guard.chmod(0o700)
    # Inherited ANSIBLE_SSH_EXECUTABLE is cleared by the platform; the guard is the ssh on PATH.
    monkeypatch.setenv("ANSIBLE_SSH_EXECUTABLE", "/nonexistent/ssh")
    monkeypatch.setenv("PATH", f"{guard_dir}{os.pathsep}{os.environ['PATH']}")
    app = create_app(tmp_path / directory, {"TESTING": True})
    manager = app.config["VPSMITH_CONTAINERS"]
    opened = manager.create("controller", "synthetic test password")
    save_state(opened.path, State(project_name="controller", target=TargetState(host="192.0.2.1")))
    client = app.test_client()
    client.set_cookie("vpsmith_access", app.config["VPSMITH_ACCESS_KEY"])
    csrf = re.search(r'name="_csrf" value="([^"]+)"', client.get("/").text)[1]
    response = client.post("/target/bootstrap", headers={"Origin": "http://localhost"}, data={"_csrf": csrf})
    assert response.status_code == 303  # Studio redirects to the live view
    operation_id = response.headers["Location"].rsplit("/", 1)[1]
    operation = app.config["VPSMITH_OPERATION_REGISTRY"].get(operation_id)
    with operation.condition:
        assert operation.condition.wait_for(lambda: operation.status != "running", timeout=30)
    assert operation.status == "failed"
    assert not load_state(opened.path).target.bootstrap_complete
    assert "no hosts matched" not in operation.output.text()
    args = json.loads(recorded.read_text())
    parsed = subprocess.run(
        [real_ssh, "-G", "-F", "/dev/null", *args[1:]], check=True, capture_output=True, text=True, timeout=5
    ).stdout
    assert "stricthostkeychecking accept-new\n" in parsed
    assert f"userknownhostsfile {opened.path}/ssh/known_hosts\n" in parsed
    assert not list(opened.path.glob("vpsmith-ansible-*"))
    manager.close()
    assert not load_state(manager.open("controller", "synthetic test password").path).target.bootstrap_complete
    manager.close()


@pytest.mark.parametrize("fail", [False, True])
def test_secret_template_uses_private_project_scratch_and_cleans_it(tmp_path, fail):
    project = tmp_path / "project"
    project.mkdir(mode=0o700)
    token = "synthetic-template-secret"
    template = tmp_path / "source.j2"
    template.write_text("{{ review_secret }}\n")
    evidence = tmp_path / "staging.json"
    validate = tmp_path / "validate.py"
    validate.write_text(
        "import json,sys\nfrom pathlib import Path\n"
        f"project = Path({str(project)!r})\n"
        "sources = list(project.glob('vpsmith-ansible-*/**/source.j2'))\nassert sources\n"
        f"assert all({token!r} in p.read_text() for p in sources)\n"
        "for source in sources:\n"
        "    parent = source.parent\n"
        "    while parent != project:\n"
        "        assert parent.stat().st_mode & 0o077 == 0\n"
        "        parent = parent.parent\n"
        f"Path({str(evidence)!r}).write_text(json.dumps([str(p) for p in sources]))\n"
        f"raise SystemExit({int(fail)})\n"
    )
    playbook = tmp_path / "template.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                dict(
                    hosts="managed",
                    gather_facts=False,
                    tasks=[
                        {
                            "name": "Render private synthetic configuration",
                            "no_log": True,
                            "diff": False,
                            "ansible.builtin.template": dict(
                                src=str(template),
                                dest=str(tmp_path / "target-secret"),
                                mode="0600",
                                validate=shlex.join([sys.executable, str(validate), "%s"]),
                            ),
                        }
                    ],
                )
            ]
        )
    )
    result = run_playbook(
        PlaybookContext(project, AnsibleTarget("127.0.0.1", "unused")),
        playbook,
        inputs={"ansible_connection": "local", "ansible_python_interpreter": sys.executable},
        secrets_map={"review_secret": token},
    )
    assert (result.returncode != 0) == fail, result.stdout + result.stderr
    assert evidence.is_file(), result.stdout + result.stderr
    assert not list(project.glob("vpsmith-ansible-*"))
    assert not list((tmp_path / "home/.ansible/tmp").glob("ansible-local-*"))
    assert token not in result.stdout + result.stderr


def test_input_and_secret_values_are_never_evaluated_as_templates(tmp_path):
    project = tmp_path / "project"
    project.mkdir(mode=0o700)
    marker = tmp_path / "evaluated"
    expression = "{{ lookup('pipe', 'touch " + str(marker) + "') }}"
    output = tmp_path / "rendered"
    playbook = tmp_path / "literal.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                dict(
                    hosts="managed",
                    gather_facts=False,
                    tasks=[
                        {
                            "name": "Write synthetic values",
                            "no_log": True,
                            "diff": False,
                            "ansible.builtin.copy": dict(
                                dest=str(output),
                                mode="0600",
                                content="{{ recovered }}|{{ label }}|{{ count + 1 }}|{{ flag }}",
                            ),
                        }
                    ],
                )
            ]
        )
    )
    result = run_playbook(
        PlaybookContext(project, AnsibleTarget("127.0.0.1", "unused")),
        playbook,
        inputs={
            "ansible_connection": "local",
            "ansible_python_interpreter": sys.executable,
            "label": "{% if true %}x{% endif %}",
            "count": 41,
            "flag": True,
        },
        secrets_map={"recovered": expression},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert output.read_text() == f"{expression}|{{% if true %}}x{{% endif %}}|42|True"


def test_input_and_secret_strings_keep_their_exact_value_and_type(tmp_path):
    project = tmp_path / "project"
    project.mkdir(mode=0o700)
    output = tmp_path / "seen.json"
    # Each changes type or value when Ansible resolves it as an unquoted scalar.
    strings = {
        "digits": "123456789012",
        "octal": "0123456789",
        "hex": "0x1F",
        "word": "true",
        "empty": "null",
        "tilde": "~",
        "date": "2026-10-18",
        "exponent": "1.5e3",
    }
    seen = "[" + ", ".join(strings) + ", password | length, count + 1, flag, vpsmith_items]"
    playbook = tmp_path / "types.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                dict(
                    hosts="managed",
                    gather_facts=False,
                    tasks=[
                        {
                            "name": "Write the values as the playbook sees them",
                            "no_log": True,
                            "diff": False,
                            "ansible.builtin.copy": dict(
                                dest=str(output), mode="0600", content="{{ " + seen + " | to_json }}"
                            ),
                        }
                    ],
                )
            ]
        )
    )
    result = run_playbook(
        PlaybookContext(project, AnsibleTarget("127.0.0.1", "unused")),
        playbook,
        inputs={
            "ansible_connection": "local",
            "ansible_python_interpreter": sys.executable,
            **strings,
            "count": 41,
            "flag": False,
            "vpsmith_items": ["007", "true"],
        },
        secrets_map={"password": "123456789012"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(output.read_text()) == [*strings.values(), 12, 42, False, ["007", "true"]]


@pytest.mark.parametrize("port", [22, 2222])
def test_fingerprint_lookup_supports_hashed_hostnames(tmp_path, port):
    target = AnsibleTarget("192.0.2.1", "unused", port)
    key = tmp_path / "host-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    (tmp_path / "ssh").mkdir()
    known_hosts = tmp_path / "ssh/known_hosts"
    host = target.host if port == 22 else f"[{target.host}]:{port}"
    known_hosts.write_text(
        "other.invalid " + key.with_suffix(".pub").read_text() + host + " " + key.with_suffix(".pub").read_text()
    )
    expected = known_host_fingerprint(tmp_path, target)
    assert expected and expected.startswith("SHA256:")
    subprocess.run(["ssh-keygen", "-H", "-f", str(known_hosts)], check=True, capture_output=True)
    assert known_host_fingerprint(tmp_path, target) == expected
    assert known_host_fingerprint(tmp_path, AnsibleTarget("missing.invalid", "unused")) is None


@pytest.mark.parametrize("entry_type", ["fifo", "absolute-link", "relative-link"])
def test_real_snapshot_archive_is_restore_compatible_before_publication(tmp_path, monkeypatch, entry_type):
    from types import SimpleNamespace

    from test_release_flow import write_package

    from vpsmith.platform import manifest as contract
    from vpsmith.platform.backup import BackupError, BackupTools
    from vpsmith.platform.backup_manager import BackupManager
    from vpsmith.platform.gitsync import GitRepo, initialize_repository
    from vpsmith.platform.releases import ReleaseRef, ReleaseSource, create_release, materialize_release
    from vpsmith.platform.secrets import ensure_local_age_identity
    from vpsmith.platform.tools import run

    for tool in ("git", "tar", "zstd", "age", "age-keygen"):
        assert shutil.which(tool), f"integration test requires {tool}"
    project, data = tmp_path / "project", tmp_path / "persistent"
    data.mkdir()
    # The real archive runs locally on this temporary directory; the path rule has its own contract tests.
    monkeypatch.setattr(contract, "DATA_ROOTS", (*contract.DATA_ROOTS, PurePosixPath(tmp_path)))
    (data / "value").write_text("synthetic snapshot data")
    if entry_type == "fifo":
        os.mkfifo(data / "entry")
    else:
        (data / "entry").symlink_to(data / "value" if entry_type == "absolute-link" else "value")
    repo = initialize_repository(project)
    write_package(repo, "core-test", "1.0.0")
    root = repo / "packages/core-test"
    manifest = yaml.safe_load((root / "module.yaml").read_text())
    manifest["persistent_paths"] = [str(data)]
    (root / "module.yaml").write_text(yaml.safe_dump(manifest))
    for action in ("stop", "start"):
        (root / "ansible" / f"{action}.yml").write_text("- hosts: managed\n  tasks: []\n")
    package, tag = create_release(ReleaseSource(GitRepo(repo, None), remote=False), "core-test")
    package = materialize_release(
        project, GitRepo(repo, None), ReleaseRef(package.id, package.version, tag), authority="local"
    )
    ensure_local_age_identity(project)
    calls = []

    def operation_runner(_context, _package, action, _inputs=None):
        calls.append(action)
        return SimpleNamespace(status="success")

    def local_execute(argv, **kwargs):
        argv = list(argv)
        if argv[0] == "ansible-playbook":
            argv[-1:-1] = [
                "--extra-vars",
                json.dumps(
                    dict(ansible_connection="local", ansible_become=False, ansible_python_interpreter=sys.executable)
                ),
            ]
        return run(argv, **kwargs)

    manager = BackupManager(
        project,
        AnsibleTarget("127.0.0.1", "unused"),
        backups=project.parent / "backups",
        tools=BackupTools(execute=local_execute, operation_runner=operation_runner),
    )
    if entry_type == "relative-link":
        artifact = manager.create(package, cause="update")
        assert manager.snapshot_info(artifact).cause == "update"
        assert calls == ["stop", "start", "validate"]
    else:
        with pytest.raises(BackupError, match="unsupported file type|unsafe link"):
            manager.create(package, cause="update")
        assert calls == ["stop", "start"]
        assert not list((project.parent / "backups/internal").iterdir())


def test_connection_values_are_never_evaluated_and_inherited_logging_is_ignored(tmp_path, monkeypatch):
    """A Jinja expression in the host would run on the controller; ansible.cfg/ANSIBLE_LOG_PATH would copy output."""
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    copies = [tmp_path / "env.log", tmp_path / "cwd.log", tmp_path / "home.log"]
    (workdir / "ansible.cfg").write_text(f"[defaults]\nlog_path = {copies[1]}\n")
    (tmp_path / "home" / ".ansible.cfg").write_text(f"[defaults]\nlog_path = {copies[2]}\n")
    monkeypatch.delenv("ANSIBLE_CONFIG")
    monkeypatch.setenv("ANSIBLE_LOG_PATH", str(copies[0]))
    monkeypatch.chdir(workdir)
    project = tmp_path / "project"
    project.mkdir(mode=0o700)
    marker = tmp_path / "evaluated"
    playbook = tmp_path / "echo.yml"
    playbook.write_text(
        yaml.safe_dump(
            [dict(hosts="managed", gather_facts=False, tasks=[{"ansible.builtin.debug": {"msg": "{{ probe }}"}}])]
        )
    )
    target = AnsibleTarget("127.0.0.1", "unused")
    # The model and AnsibleTarget reject such hosts; this checks the Ansible boundary on its own.
    object.__setattr__(target, "host", "h{{ lookup('pipe', 'touch " + str(marker) + "') }}")
    result = run_playbook(
        PlaybookContext(project, target),
        playbook,
        inputs={"ansible_connection": "local", "ansible_python_interpreter": sys.executable, "probe": "visible"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "visible" in result.stdout
    assert not marker.exists()
    assert not [path for path in copies if path.exists()]
