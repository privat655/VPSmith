import unittest
from itertools import pairwise
from pathlib import Path, PurePosixPath

import yaml
from playbook_yaml import load_playbook

from vpsmith.platform.bootstrap import render_cloud_init
from vpsmith.platform.manifest import load_package

ROOT = Path(__file__).parents[2]
PACKAGE_ROOT = ROOT / "packages-examples" / "core-ubuntu26-podman"
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB test"


def _walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from _walk_tasks(task.get(section, []))


def _playbook_tasks():
    """Each task of `tasks` and `handlers` (not `pre_tasks`) of the first play of a Core playbook, with the playbook."""
    for playbook in sorted((PACKAGE_ROOT / "ansible").glob("*.yml")):
        if playbook.name == "vars.yml":
            continue
        play = load_playbook(playbook)[0]
        for task in _walk_tasks(play.get("tasks", []) + play.get("handlers", [])):
            yield playbook, task


class CorePackageContractTests(unittest.TestCase):
    def assert_attributes(self, item, **values):
        """The item has the value of each attribute, in the sequence of the attributes."""
        for name, value in values.items():
            self.assertEqual(getattr(item, name), value)

    def assert_in_order(self, *positions):
        """Each position is less than the next position."""
        for position, later in pairwise(positions):
            self.assertLess(position, later)

    def test_default_core_is_a_normal_core_package(self):
        self.assert_attributes(
            load_package(PACKAGE_ROOT),
            id="core-ubuntu26-podman",
            kind="core",
            version="1.0.0",
            platform={"os": "ubuntu", "release": "26.04", "arch": "amd64"},
            persistent_paths=(
                "/srv/vpsmith/core-ubuntu26-podman/authelia",
                "/srv/vpsmith/core-ubuntu26-podman/caddy/data",
            ),
        )

    def test_core_stops_services_around_snapshot_and_restore(self):
        for operation, state in (("stop", "stopped"), ("start", "started")):
            play = load_playbook(PACKAGE_ROOT / "ansible" / f"{operation}.yml")[0]
            task = next(task for task in play["tasks"] if "ansible.builtin.systemd_service" in task)
            self.assertEqual(task["ansible.builtin.systemd_service"]["state"], state)
            self.assertEqual(set(task["loop"]), {"authelia.service", "caddy.service"})

    def test_application_routes_are_not_core_persistent_data(self):
        package = load_package(PACKAGE_ROOT)
        site = PurePosixPath("/srv/vpsmith/core-ubuntu26-podman/caddy/sites/n8n-podman.caddy")
        for path in package.persistent_paths:
            self.assertFalse(site == PurePosixPath(path) or PurePosixPath(path) in site.parents, path)

    def test_swap_is_one_simple_package_owned_value(self):
        package = load_package(PACKAGE_ROOT)
        swap = next(item for item in package.inputs if item.id == "swap")
        self.assertEqual(swap.type, "string")
        self.assertFalse(swap.required)
        self.assertEqual(swap.default, "auto")
        for word in ("none", "preserve", "GiB"):
            self.assertIn(word, swap.help)

    def test_authelia_secrets_are_declared_as_secret_metadata_only(self):
        package = load_package(PACKAGE_ROOT)
        self.assertEqual(
            {item.id: item.source for item in package.secrets},
            {
                "authelia_admin_password": "user",
                "authelia_session_secret": "generated",
                "authelia_storage_encryption_key": "generated",
                "authelia_jwt_secret": "generated",
            },
        )
        manifest = yaml.safe_load((PACKAGE_ROOT / "module.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("containers", manifest)
        self.assertNotIn("caddy", manifest)
        self.assertNotIn("authelia", manifest)
        for secret in manifest["secrets"]:
            self.assertEqual(set(secret) <= {"id", "source", "pattern", "label", "help"}, True)
        password = next(item for item in manifest["secrets"] if item["source"] == "user")
        self.assertEqual(password["id"], "authelia_admin_password")
        self.assertNotIn("hash", password["label"].lower())

    def test_cloud_init_is_minimal_ssh_only_bootstrap_under_16_kib(self):
        package = load_package(PACKAGE_ROOT)
        rendered = render_cloud_init(package, ssh_public_key=PUBLIC_KEY)
        self.assertLess(len(rendered.encode("utf-8")), 16 * 1024)
        cloud = yaml.safe_load(rendered)
        self.assertIs(cloud["disable_root"], True)
        self.assertIs(cloud["ssh_pwauth"], False)
        user = next(item for item in cloud["users"] if item.get("name") == "vpsmith")
        self.assertIn(PUBLIC_KEY, user["ssh_authorized_keys"])
        self.assertEqual(user["sudo"], "ALL=(ALL) NOPASSWD:ALL")
        self.assertTrue(user["lock_passwd"])
        for name in ("python3", "ufw"):
            self.assertIn(name, cloud["packages"])
        text = rendered.lower()
        for setting in ("permitrootlogin no", "passwordauthentication no", "ufw, allow, 22/tcp"):
            self.assertIn(setting, text)
        for absent in ("ufw, allow, 80/tcp", "ufw, allow, 443/tcp", "podman", "caddy", "authelia"):
            self.assertNotIn(absent, text)

    def test_cloud_init_and_apply_own_one_identical_early_ssh_fragment(self):
        package = load_package(PACKAGE_ROOT)
        cloud = yaml.safe_load(render_cloud_init(package, ssh_public_key=PUBLIC_KEY))
        cloud_ssh = next(item for item in cloud["write_files"] if "sshd_config.d" in item["path"])
        play = load_playbook(PACKAGE_ROOT / "ansible" / "apply.yml")[0]
        apply_ssh = next(task for task in play["tasks"] if task["name"] == "Enforce SSH defense in depth")
        self.assertEqual(cloud_ssh["path"], "/etc/ssh/sshd_config.d/00-vpsmith.conf")
        self.assertEqual(apply_ssh["ansible.builtin.copy"]["dest"], cloud_ssh["path"])
        self.assertEqual(apply_ssh["ansible.builtin.copy"]["content"], cloud_ssh["content"])
        package_text = "\n".join(
            path.read_text(encoding="utf-8") for path in PACKAGE_ROOT.rglob("*.*") if path.is_file()
        )
        self.assertNotIn("99-vpsmith", package_text)

        task_names = [task["name"] for task in play["tasks"]]
        syntax = task_names.index("Validate SSH configuration syntax before reload")
        reload_ssh = task_names.index("Reload SSH after validated configuration change")
        self.assertLess(syntax, reload_ssh)
        self.assertEqual(play["tasks"][syntax]["ansible.builtin.command"], "/usr/sbin/sshd -t")

    def test_ufw_collection_is_pinned_and_firewall_is_enabled_safely(self):
        requirements = yaml.safe_load((ROOT / "requirements.yml").read_text(encoding="utf-8"))
        self.assertEqual(requirements, {"collections": [{"name": "community.general", "version": "13.5.0"}]})
        play = load_playbook(PACKAGE_ROOT / "ansible" / "apply.yml")[0]
        tasks = list(_walk_tasks(play["tasks"]))
        ufw_tasks = [task for task in tasks if "community.general.ufw" in task]
        self.assertGreaterEqual(len(ufw_tasks), 8)
        self.assertFalse(any("ansible.builtin.ufw" in task for task in tasks))

        names = [task["name"] for task in play["tasks"]]
        ssh = names.index("Allow the managed SSH port through UFW before enabling it")
        self.assertIn("ansible_port", play["tasks"][ssh]["community.general.ufw"]["port"])
        outgoing = names.index("Allow outgoing traffic by default before enabling UFW")
        incoming = names.index("Deny incoming traffic by default before enabling UFW")
        enabled = names.index("Enable UFW after safe policies and SSH access are present")
        self.assert_in_order(ssh, outgoing, incoming, enabled)
        self.assertEqual(play["tasks"][outgoing]["community.general.ufw"]["policy"], "allow")
        self.assertEqual(play["tasks"][incoming]["community.general.ufw"]["policy"], "deny")

    def test_runtime_files_pin_images_by_digest_and_keep_edge_ports_loopback_only(self):
        variables = load_playbook(PACKAGE_ROOT / "ansible" / "vars.yml")
        for name in ("caddy_image", "authelia_image"):
            self.assertRegex(variables[name], r"^docker\.io/[a-z0-9./-]+@sha256:[0-9a-f]{64}$", name)
        caddy = (PACKAGE_ROOT / "templates" / "caddy.container.j2").read_text(encoding="utf-8")
        authelia = (PACKAGE_ROOT / "templates" / "authelia.container.j2").read_text(encoding="utf-8")
        self.assertIn("Image={{ caddy_image }}", caddy)
        self.assertIn("Image={{ authelia_image }}", authelia)
        for port in ("127.0.0.1:8080:80", "127.0.0.1:8443:443"):
            self.assertIn(port, caddy)
        self.assertNotIn("PublishPort=", authelia)

    def test_containers_run_under_an_unprivileged_runtime_user(self):
        variables = load_playbook(PACKAGE_ROOT / "ansible" / "vars.yml")
        cloud = yaml.safe_load(render_cloud_init(load_package(PACKAGE_ROOT), ssh_public_key=PUBLIC_KEY))
        ssh_users = {user["name"] for user in cloud["users"] if isinstance(user, dict)}
        self.assertEqual(variables["runtime_user"], "vpsmith-run")
        self.assertNotIn(variables["runtime_user"], ssh_users)
        play = load_playbook(PACKAGE_ROOT / "ansible" / "apply.yml")[0]
        tasks = list(_walk_tasks(play["tasks"]))
        created = next(task["ansible.builtin.user"] for task in tasks if "ansible.builtin.user" in task)
        self.assertEqual(created, {"name": "{{ runtime_user }}", "shell": "/usr/sbin/nologin", "create_home": True})
        packages = next(task["ansible.builtin.apt"]["name"] for task in tasks if "ansible.builtin.apt" in task)
        self.assertIn("acl", packages)  # become_user to another unprivileged user shares module files via ACLs
        for playbook, task in _playbook_tasks():
            if "become_user" in task:
                where = f"{playbook.name}:{task['name']}"
                self.assertEqual(task["become_user"], "{{ runtime_user }}", where)
                self.assertEqual(task["environment"], "{{ runtime_env }}", where)

    def test_the_runtime_user_gets_a_fixed_subordinate_id_range_so_safety_points_restore_on_a_new_server(self):
        variables = load_playbook(PACKAGE_ROOT / "ansible" / "vars.yml")
        self.assertEqual((variables["runtime_subid_start"], variables["runtime_subid_count"]), (165536, 65536))
        play = load_playbook(PACKAGE_ROOT / "ansible" / "apply.yml")[0]
        names = [task.get("name") for task in _walk_tasks(play["tasks"])]
        # Checked before the account exists, pinned right after it is created, before Podman ever runs.
        order = [
            "Check whether the runtime user exists already",
            "Create the unprivileged container runtime user",
            "Refuse to move the container owners of an existing runtime user",
            "Refuse a fixed range another account uses",
            "Assign the fixed range",
            "Enable lingering for the rootless runtime user",
        ]
        self.assertEqual([names.index(name) for name in order], sorted(names.index(name) for name in order))
        pinned = next(task for task in _walk_tasks(play["tasks"]) if task.get("name") == "Assign the fixed range")
        self.assertEqual(
            pinned["ansible.builtin.lineinfile"]["line"],
            "{{ runtime_user }}:{{ runtime_subid_start }}:{{ runtime_subid_count }}",
        )
        validate = load_playbook(PACKAGE_ROOT / "ansible" / "validate.yml")[0]
        checks = [task for task in _walk_tasks(validate["tasks"]) if "ansible.builtin.assert" in task]
        self.assertTrue(any("runtime_subid_lines" in str(task["ansible.builtin.assert"]["that"]) for task in checks))

    def test_apps_reload_caddy_through_the_admin_socket_and_attach_by_drop_in(self):
        caddyfile = (PACKAGE_ROOT / "templates" / "Caddyfile.j2").read_text(encoding="utf-8")
        self.assertIn("admin unix//run/caddy-admin.sock", caddyfile)
        self.assertNotIn("admin off", caddyfile)
        apply_text = (PACKAGE_ROOT / "ansible" / "apply.yml").read_text(encoding="utf-8")
        self.assertIn('"{{ quadlet_dir }}/caddy.container.d"', apply_text)
        readme = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        for interface in (
            "vpsmith-run",
            "caddy.container.d/50-<app-id>.conf",
            "caddy reload",
            "caddy/sites/<app-id>.caddy",
        ):
            self.assertIn(interface, readme)

    def test_runtime_mounts_match_apply_owned_paths(self):
        apply_text = (PACKAGE_ROOT / "ansible" / "apply.yml").read_text(encoding="utf-8")
        authelia = (PACKAGE_ROOT / "templates" / "authelia.container.j2").read_text(encoding="utf-8")
        caddy = (PACKAGE_ROOT / "templates" / "caddy.container.j2").read_text(encoding="utf-8")
        for path in (
            "{{ core_root }}/authelia/config",
            "{{ core_root }}/authelia/data",
            "{{ core_root }}/authelia/secrets",
            "{{ core_root }}/caddy/Caddyfile",
            "{{ core_root }}/caddy/sites",
            "{{ core_root }}/caddy/data",
            "{{ core_root }}/caddy/config",
        ):
            self.assertIn(path, apply_text)
            self.assertIn(path, authelia + caddy)
        self.assertIn("{{ core_root }}/authelia/config:/config:ro", authelia)
        self.assertIn("{{ core_root }}/authelia/data:/data", authelia)
        self.assertIn("{{ core_root }}/authelia/secrets:/secrets:ro", authelia)
        for secret_name in ("SESSION_SECRET", "STORAGE_ENCRYPTION_KEY", "JWT_SECRET"):
            self.assertIn(secret_name, apply_text)
            self.assertIn(secret_name, authelia)

    def test_rootless_edge_uses_nomap_network_alias_and_socket_activation(self):
        apply_text = (PACKAGE_ROOT / "ansible" / "apply.yml").read_text(encoding="utf-8")
        caddy = (PACKAGE_ROOT / "templates" / "caddy.container.j2").read_text(encoding="utf-8")
        authelia = (PACKAGE_ROOT / "templates" / "authelia.container.j2").read_text(encoding="utf-8")
        caddyfile = (PACKAGE_ROOT / "templates" / "Caddyfile.j2").read_text(encoding="utf-8")
        config = (PACKAGE_ROOT / "templates" / "authelia-configuration.yml.j2").read_text(encoding="utf-8")
        for container in (caddy, authelia):
            self.assertIn("UserNS=nomap", container)
        self.assertIn("NetworkAlias=authelia", authelia)
        self.assertIn("reverse_proxy authelia:9091", caddyfile)
        for mapping in ("/etc/subuid", "/etc/subgid", "nomap_uid.stdout | trim", "nomap_gid.stdout | trim"):
            self.assertIn(mapping, apply_text)
        self.assertNotIn("podman, unshare, chown", apply_text)
        for data_file in ("path: /data/db.sqlite3", "filename: /data/notification.txt"):
            self.assertIn(data_file, config)
        for activation in (
            "ListenStream=0.0.0.0:80",
            "ListenStream=0.0.0.0:443",
            "systemd-socket-proxyd",
            "127.0.0.1:8080",
            "127.0.0.1:8443",
        ):
            self.assertIn(activation, apply_text)
        self.assertNotIn("socat", apply_text)

    def test_secret_material_is_written_only_from_vpsmith_secrets_with_no_log(self):
        apply_text = (PACKAGE_ROOT / "ansible" / "apply.yml").read_text(encoding="utf-8")
        for name in (
            "authelia_admin_password",
            "authelia_session_secret",
            "authelia_storage_encryption_key",
            "authelia_jwt_secret",
        ):
            self.assertIn(f"vpsmith_secrets.{name}", apply_text)
        self.assertIn("no_log: true", apply_text)
        self.assertIn("diff: false", apply_text)

    def test_plaintext_password_is_hashed_via_tty_stdin_and_never_a_password_argument(self):
        apply_text = (PACKAGE_ROOT / "ansible" / "apply.yml").read_text(encoding="utf-8")
        self.assertNotIn("--password", apply_text)
        for step in (
            "script",
            "podman run --rm --log-driver none --interactive --tty",  # the terminal echoes the password
            "{{ authelia_image }} authelia crypto hash validate",
            "The password matches the digest.",
            "{{ authelia_image }} authelia crypto hash generate argon2 --no-confirm",
            'stdin: "{{ vpsmith_secrets.authelia_admin_password }}\\n"',
        ):
            self.assertIn(step, apply_text)

        play = yaml.safe_load(apply_text)[0]
        protected = {
            "Build the package-local secret namespace",
            "Validate Authelia secret shape",
            "Read the stored Authelia admin password digest",
            "Select the stored Authelia admin password digest",
            "Validate the supplied password against the stored Authelia digest",
            "Generate an Argon2id digest with the pinned Authelia image",
            "Select the generated Authelia admin password digest",
            "Require a valid Argon2id Authelia admin password digest",
            "Persist only the Authelia admin password digest",
            "Write Authelia secrets",
            "Render Authelia users database",
            "Render Authelia configuration",
        }
        tasks = {task["name"]: task for task in [*play["pre_tasks"], *_walk_tasks(play["tasks"])]}
        for name in protected:
            self.assertIs(tasks[name].get("no_log"), True, name)
            self.assertIs(tasks[name].get("diff"), False, name)

        persisted = tasks["Persist only the Authelia admin password digest"]["ansible.builtin.copy"]
        self.assertEqual(persisted["mode"], "0600")
        self.assertEqual(persisted["content"], "{{ authelia_admin_password_digest }}\n")

    def test_public_edge_is_reachable_before_caddy_and_cleans_only_new_rules(self):
        play = load_playbook(PACKAGE_ROOT / "ansible" / "apply.yml")[0]
        names = [task["name"] for task in play["tasks"]]
        sockets = names.index("Enable root-owned edge sockets")
        http = names.index("Allow HTTP through UFW before starting Caddy")
        https = names.index("Allow HTTPS through UFW before starting Caddy")
        handlers = names.index("Apply deferred rootless service changes after the edge is reachable")
        caddy = names.index("Start rootless Caddy Quadlet after the ACME path is reachable")
        health = names.index("Verify public certificate HTTPS health")
        self.assert_in_order(sockets, http, https, handlers, caddy, health)

        public = play["tasks"][health]
        health_argv = public["block"][0]["ansible.builtin.command"]["argv"]
        self.assertIn("https://auth.{{ base_domain }}/api/health", health_argv)
        self.assertNotIn("--insecure", health_argv)
        cleanup = public["rescue"][:2]
        conditions = ("edge_http_rule.changed | default(false)", "edge_https_rule.changed | default(false)")
        for index, condition in enumerate(conditions):
            self.assertEqual(cleanup[index]["when"], condition)
        self.assertTrue(all(task["community.general.ufw"]["delete"] for task in cleanup))
        self.assertEqual(
            [task["community.general.ufw"]["comment"] for task in cleanup],
            ["VPSmith edge HTTP", "VPSmith edge HTTPS"],
        )

    def test_validate_playbook_is_read_only(self):
        play = load_playbook(PACKAGE_ROOT / "ansible" / "validate.yml")[0]
        read_only = {"assert", "command", "debug", "getent", "stat"}
        for task in play.get("tasks", []):
            modules = [key for key in task if key.startswith("ansible.builtin.")]
            self.assertEqual(len(modules), 1, task.get("name"))
            self.assertIn(modules[0].removeprefix("ansible.builtin."), read_only)
            if modules[0] == "ansible.builtin.command":
                self.assertIs(task.get("changed_when"), False, task.get("name"))

    def test_validate_checks_released_images_and_only_warns_about_a_pending_reboot(self):
        play = load_playbook(PACKAGE_ROOT / "ansible" / "validate.yml")[0]
        self.assertEqual(play["environment"], {"LC_ALL": "C.UTF-8"})
        tasks = {task["name"]: task for task in play["tasks"]}
        images = tasks["Validate the Core runs its released images"]["ansible.builtin.assert"]["that"]
        self.assertEqual(images, ["core_images.stdout_lines == [caddy_image, authelia_image]"])
        self.assertEqual(
            tasks["Check whether a reboot is pending"]["ansible.builtin.stat"], {"path": "/run/reboot-required"}
        )
        warning = tasks["Report a pending reboot"]
        self.assertIn("ansible.builtin.debug", warning)
        self.assertEqual(warning["when"], "reboot_required.stat.exists")


if __name__ == "__main__":
    unittest.main()
