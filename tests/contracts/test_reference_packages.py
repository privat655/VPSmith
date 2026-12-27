import re
from pathlib import Path

import yaml
from playbook_yaml import load_playbook

from vpsmith.platform.manifest import load_package

ROOT = Path(__file__).parents[2]
REFERENCE_PACKAGE_IDS = ("n8n-podman",)
CORE_ID = "core-ubuntu26-podman"
OPERATIONS = ("apply", "validate", "start", "stop", "restart", "logs", "remove")
MUTATING_VALIDATE_MODULES = (
    "ansible.builtin.copy:",
    "ansible.builtin.file:",
    "ansible.builtin.template:",
    "ansible.builtin.systemd_service:",
    "ansible.builtin.apt:",
)


def reference_packages():
    return [load_package(ROOT / "packages-examples" / package_id) for package_id in REFERENCE_PACKAGE_IDS]


def test_reference_package_uses_the_generic_application_contract():
    loaded = reference_packages()
    assert [package.id for package in loaded] == list(REFERENCE_PACKAGE_IDS)
    assert all(package.kind == "app" for package in loaded)
    assert all(package.core == CORE_ID for package in loaded)
    assert all(package.version == "1.0.0" for package in loaded)
    for package in loaded:
        assert all(path.startswith(f"/srv/vpsmith/{package.id}/") for path in package.persistent_paths)
        for operation in OPERATIONS:
            assert (package.path / "ansible" / f"{operation}.yml").is_file()


def test_reference_package_keeps_runtime_topology_and_digest_pinned_images_inside_package():
    for package in reference_packages():
        text = "\n".join(path.read_text(encoding="utf-8") for path in package.path.rglob("*") if path.is_file())
        variables = load_playbook(package.path / "ansible" / "vars.yml")
        images = {name: value for name, value in variables.items() if name.endswith("_image")}
        assert images, package.id
        assert all(re.fullmatch(r"docker\.io/[a-z0-9./-]+@sha256:[0-9a-f]{64}", image) for image in images.values())
        assert sorted(re.findall(r"^Image=(.+)$", text, re.MULTILINE)) == [
            f"{{{{ {name} }}}}" for name in sorted(images)
        ]
        assert "PublishPort=" not in text
        # Apps join their own edge network; the Core network connects only Caddy and Authelia.
        assert "vpsmith.network" not in text
        assert f"caddy.container.d/50-{package.id}.conf" in text
        assert f"/srv/vpsmith/core-ubuntu26-podman/caddy/sites/{package.id}.caddy" in text
        assert "/run/user/1000" not in text


def _play_tasks(plays):
    """The `pre_tasks` and then the `tasks` of each play, in their sequence."""
    return [task for play in plays for section in ("pre_tasks", "tasks") for task in play.get(section, [])]


def _tasks_matching(tasks, pattern):
    """The tasks whose YAML text has a match for the pattern, in their sequence."""
    return (task for task in tasks if re.search(pattern, yaml.safe_dump(task, sort_keys=False)))


def test_reference_package_secrets_only_flow_through_vpsmith_secrets_and_no_log():
    for package in reference_packages():
        apply_text = (package.path / "ansible" / "apply.yml").read_text(encoding="utf-8")
        tasks = _play_tasks(yaml.safe_load(apply_text))
        for secret in package.secrets:
            assert f"vpsmith_secrets.{secret.id}" in apply_text
            for task in _tasks_matching(tasks, r"{{\s*" + re.escape(secret.id) + r"\s*}}"):
                assert task.get("name") == "Build the package-local secret namespace"
                assert task.get("no_log") is True
        for task in _tasks_matching(tasks, r"vpsmith_secrets\."):
            assert task.get("no_log") is True, f"{package.id}:{task.get('name')} must use no_log"


def test_reference_validation_is_read_only():
    for package in reference_packages():
        text = (package.path / "ansible" / "validate.yml").read_text(encoding="utf-8")
        for forbidden in MUTATING_VALIDATE_MODULES:
            assert forbidden not in text, f"{package.id} validate uses {forbidden}"
        assert "changed_when: false" in text


def test_n8n_declares_expected_persistent_paths():
    package = reference_packages()[0]
    assert set(package.persistent_paths) == {
        "/srv/vpsmith/n8n-podman/n8n",
        "/srv/vpsmith/n8n-podman/postgres",
    }


def _package_text(package_id: str) -> str:
    root = ROOT / "packages-examples" / package_id
    return "\n".join(path.read_text(encoding="utf-8") for path in root.rglob("*") if path.is_file())


def test_n8n_isolates_postgres_and_exposes_only_listed_webhook_paths():
    text = _package_text("n8n-podman")
    assert "ContainerName=n8n-podman-postgres" in text
    assert "NetworkName=n8n-podman-internal\nInternal=true" in text
    assert "NetworkName=n8n-podman-edge" in text
    assert "DB_POSTGRESDB_HOST=postgres" in text
    assert "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256" in text
    assert "forward_auth authelia:9091" in text
    assert "N8N_ENCRYPTION_KEY_FILE=/run/secrets/n8n_encryption_key" in text
    assert "/webhook/*" not in text and "/webhook-test/*" not in text
    assert "@webhook expression `{http.request.orig_uri.path} in {{ public_paths | to_json }}`" in text
    webhook = next(item for item in reference_packages()[0].inputs if item.id == "public_webhook_paths")
    assert (webhook.type, webhook.default) == ("string", "")


def test_servers_under_one_domain_keep_their_logins_apart():
    # A browser sends the cookie of example.org to vps.example.org too, so each Core needs its own cookie name.
    core = ROOT / "packages-examples" / CORE_ID
    cookie = load_playbook(core / "ansible" / "vars.yml")["core_session_cookie"]
    assert cookie == "authelia_session_{{ base_domain | lower | regex_replace('[^a-z0-9]', '_') }}"
    authelia = yaml.safe_load((core / "templates" / "authelia-configuration.yml.j2").read_text(encoding="utf-8"))
    assert authelia["session"]["name"] == "{{ core_session_cookie }}"
    site = (ROOT / "packages-examples/n8n-podman/templates/site.caddy.j2").read_text(encoding="utf-8")
    hidden = (
        'reverse_proxy n8n-podman:5678 {\n            header_up Cookie "(authelia_session[A-Za-z0-9_]*)=[^;]+" "$1=_"'
    )
    assert site.count("reverse_proxy") == site.count(hidden) == 2


def test_long_oauth_callbacks_fit_into_the_authelia_buffers():
    template = ROOT / "packages-examples" / CORE_ID / "templates" / "authelia-configuration.yml.j2"
    assert yaml.safe_load(template.read_text(encoding="utf-8"))["server"]["buffers"] == {"read": 16384, "write": 16384}


def test_n8n_name_does_not_leak_into_shared_platform_or_automation():
    common = []
    for root in (ROOT / "src" / "vpsmith", ROOT / "automation"):
        if root.exists():
            common.extend(
                path.read_text(encoding="utf-8", errors="replace") for path in root.rglob("*") if path.is_file()
            )
    text = "\n".join(common).lower()
    assert "n8n" not in text


def _all_tasks(tasks):
    for task in tasks or ():
        yield task
        for section in ("block", "rescue", "always"):
            yield from _all_tasks(task.get(section))


def _example_plays():
    for playbook in sorted((ROOT / "packages-examples").rglob("ansible/*.yml")):
        if playbook.name != "vars.yml":
            for play in load_playbook(playbook):
                yield playbook, play


def _example_tasks():
    for playbook, play in _example_plays():
        for section in ("pre_tasks", "tasks", "handlers"):
            for task in _all_tasks(play.get(section)):
                yield playbook, task


def test_every_example_no_log_task_also_disables_diff():
    for playbook, task in _example_tasks():
        if task.get("no_log") is True:
            assert task.get("diff") is False, f"{playbook}:{task.get('name')} needs diff: false"


def test_n8n_secrets_are_mounted_files_not_container_environment():
    text = _package_text("n8n-podman")
    assert "POSTGRES_PASSWORD_FILE=" in text and "DB_POSTGRESDB_PASSWORD_FILE=" in text
    assert "N8N_ENCRYPTION_KEY_FILE=" in text
    for name in ("POSTGRES_PASSWORD=", "DB_POSTGRESDB_PASSWORD=", "N8N_ENCRYPTION_KEY="):
        assert name not in text


def test_example_input_patterns_reject_trailing_newlines():
    for playbook in (ROOT / "packages-examples").rglob("ansible/*.yml"):
        for pattern in re.findall(r"is match\('([^']+)'\)", playbook.read_text(encoding="utf-8")):
            if "stdout" in pattern:
                continue
            assert not pattern.endswith("$"), f"{playbook}: {pattern} accepts a trailing newline"


def test_examples_use_only_the_pinned_collections():
    # requirements.yml pins community.general only; nothing else is installed on the controller.
    for playbook, task in _example_tasks():
        modules = [key for key in task if "." in key and key not in {"block", "rescue", "always"}]
        if "block" not in task:
            assert len(modules) == 1, f"{playbook}:{task.get('name')}"
            assert modules[0].startswith(("ansible.builtin.", "community.general.")), f"{playbook}:{modules[0]}"


def test_examples_never_hide_failures():
    for playbook, task in _example_tasks():
        assert "ignore_errors" not in task, f"{playbook}:{task.get('name')}"
        if task.get("failed_when") is False:
            # Tolerated only when a later task asserts on the registered result.
            assert "register" in task, f"{playbook}:{task.get('name')}"


def test_examples_set_data_ownership_instead_of_recursive_chown_on_start():
    for package_id in ("core-ubuntu26-podman", "n8n-podman"):
        assert not re.search(r"^Volume=.*:[a-zA-Z,]*\bU\b", _package_text(package_id), re.MULTILINE), package_id


def test_example_service_logs_show_what_they_read():
    # Ansible prints a command's output only when a task shows it; otherwise the Dienstprotokoll stays empty.
    playbooks = sorted((ROOT / "packages-examples").glob("*/ansible/logs.yml"))
    assert playbooks
    for playbook in playbooks:
        tasks = list(_all_tasks(load_playbook(playbook)[0]["tasks"]))
        registered = {task["register"] for task in tasks if "ansible.builtin.command" in task and "register" in task}
        shown = " ".join(str(task["ansible.builtin.debug"]) for task in tasks if "ansible.builtin.debug" in task)
        assert registered, f"{playbook}: the log read registers no result"
        assert all(f"{name}.stdout" in shown for name in registered), f"{playbook}: a debug task must show the logs"
