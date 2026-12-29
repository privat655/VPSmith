import json
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .checks import SSH_PORT, is_port, ssh_user, target_host
from .secrets import temporary_vars
from .tools import ProcessOptions, run

# Inherited Ansible settings may log output, load callbacks or weaken host-key checks.
# Only these pass through; every other ANSIBLE_* variable is cleared for each run.
INHERITED_ANSIBLE_SETTINGS = frozenset({"ANSIBLE_COLLECTIONS_PATH", "ANSIBLE_HOME", "ANSIBLE_REMOTE_TEMP"})


UNREACHABLE = 4  # the exit code of ansible-playbook if it cannot connect to the target
FAILURE_MESSAGE = re.compile(r'"msg": ("(?:[^"\\]|\\.)*")')


class AnsibleError(ValueError):
    def __init__(self, message, *, exit_code=None, output=""):
        super().__init__(message)
        self.exit_code = exit_code
        self.output = output


@dataclass(frozen=True, slots=True)
class AnsibleTarget:
    host: str
    user: str
    port: int = SSH_PORT

    def __post_init__(self):
        target_host(self.host, AnsibleError)
        ssh_user(self.user, AnsibleError)
        if not is_port(self.port):
            raise AnsibleError("The SSH port must be a number from 1 to 65535.")

    @property
    def known_hosts_name(self) -> str:
        """The name of the target in `known_hosts`. OpenSSH adds the port if it is not 22."""
        return self.host if self.port == SSH_PORT else f"[{self.host}]:{self.port}"


@dataclass(frozen=True, slots=True)
class PlaybookContext:
    """The project folder and the target of a playbook, and the functions that it uses. Tests give a fake `execute`.

    `private_key` replaces the key of the project for one playbook. `output_callback` gets each output line.
    """

    data_dir: Path
    target: AnsibleTarget
    output_callback: Callable | None = None
    private_key: Path | None = None
    execute: Callable = run


def connection_vars(target: AnsibleTarget, data_dir: Path) -> dict:
    """Connection settings; passed as ``!unsafe`` data so Ansible never evaluates them as Jinja."""
    known_hosts = Path(data_dir).resolve() / "ssh" / "known_hosts"
    # Preserve quotes through Ansible's splitter for OpenSSH's own option parser.
    quoted_hosts = '"' + str(known_hosts).replace("\\", "\\\\").replace('"', '\\"') + '"'
    ssh_args = " ".join(
        (
            # No user or system ssh_config: proxies, multiplexing or extra keys there are not project settings.
            f"-F {os.devnull}",
            "-o StrictHostKeyChecking=accept-new",
            "-o " + shlex.quote(f"UserKnownHostsFile={quoted_hosts}"),
            "-o BatchMode=yes",
            "-o IdentitiesOnly=yes",
            "-o ConnectTimeout=30",
            "-o ServerAliveInterval=30",
            "-o ServerAliveCountMax=4",
        )
    )
    return {
        "ansible_host": target.host,
        "ansible_port": target.port,
        "ansible_ssh_args": ssh_args,
        # sftp only: after sftp and scp fail, Ansible's default pipes the whole file through controller memory,
        # which turns one failed transfer into minutes of buffering that end in a bare "Task failed.".
        "ansible_ssh_transfer_method": "sftp",
    }


def playbook_argv(playbook: Path, target: AnsibleTarget, data_dir: Path, private_key: Path | None = None) -> list[str]:
    """The command line; connection values follow separately as an ``@file`` (see ``run_playbook``).

    ``private_key`` replaces the project's key for one run: Studio connects with a new key before it switches.
    """
    data_dir = Path(data_dir).resolve()
    private_key = Path(private_key).resolve() if private_key else data_dir / "ssh" / "id_ed25519"
    return [
        "ansible-playbook",
        # A failed or rescued run must not drop restarts that earlier changes already notified.
        "--force-handlers",
        "-i",
        "managed,",
        "-c",
        "ssh",
        "-u",
        target.user,
        "--private-key",
        str(private_key),
        str(playbook),
    ]


def run_playbook(
    context: PlaybookContext, playbook: Path, inputs: dict | None = None, secrets_map: dict | None = None
) -> subprocess.CompletedProcess[str]:
    """Run trusted package code with project-private controller scratch and vars."""
    data_dir = Path(context.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    argv = playbook_argv(playbook, context.target, data_dir, context.private_key)
    with tempfile.TemporaryDirectory(prefix="vpsmith-ansible-", dir=data_dir) as temporary:
        # An empty private config replaces ansible.cfg in cwd, HOME and /etc (log_path, callbacks).
        config = Path(temporary) / "ansible.cfg"
        config.write_text("", encoding="utf-8")
        env = {
            **{name: None for name in os.environ if name.startswith("ANSIBLE_")},
            **{name: os.environ[name] for name in INHERITED_ANSIBLE_SETTINGS if name in os.environ},
            "ANSIBLE_CONFIG": str(config),
            "ANSIBLE_HOST_KEY_CHECKING": "True",
            "ANSIBLE_SSH_HOST_KEY_CHECKING": "True",
            "ANSIBLE_INVENTORY_ENABLED": "host_list",
            "ANSIBLE_INVENTORY_UNPARSED_FAILED": "True",
            "ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "True",
            # A module runs over one SSH connection instead of separate ones to copy, run and clean up.
            "ANSIBLE_PIPELINING": "True",
            "ANSIBLE_LOCAL_TEMP": temporary,
        }
        # Connection values come last: package data never overrides the target or host-key settings.
        variables = {**(inputs or {}), **connection_vars(context.target, data_dir)}
        with temporary_vars(Path(temporary), variables, secrets_map or {}) as vars_path:
            argv[-1:-1] = ["--extra-vars", f"@{vars_path}"]
            output_callback = context.output_callback or (lambda line: None)
            return context.execute(argv, options=ProcessOptions(env=env), output_callback=output_callback)


def run_automation(context: PlaybookContext, name: str, values: dict, secrets_map: dict | None = None) -> None:
    playbook = Path(__file__).parents[3] / "automation" / name
    try:
        completed = run_playbook(context, playbook, values, secrets_map)
    except OSError as exc:
        raise AnsibleError(f"{name} could not be started") from exc
    if completed.returncode != 0:
        raise AnsibleError(
            f"{name} failed with exit code {completed.returncode}",
            exit_code=completed.returncode,
            output=completed.stdout or "",
        )


def failure_message(output: str) -> str:
    """The message of the last failed task in the output of a playbook, or an empty text."""
    messages = FAILURE_MESSAGE.findall(output)
    return json.loads(messages[-1]) if messages else ""


def reset_known_host(data_dir: Path, target: AnsibleTarget, *, execute=run) -> bool:
    """Forget the configured target's OpenSSH host key after explicit confirmation."""
    known_hosts = Path(data_dir) / "ssh" / "known_hosts"
    if not known_hosts.is_file():
        return False
    try:
        completed = execute(["ssh-keygen", "-R", target.known_hosts_name, "-f", str(known_hosts)])
    except OSError as exc:
        raise AnsibleError("could not reset the target host key") from exc
    if completed.returncode != 0:
        raise AnsibleError(f"ssh-keygen -R failed with exit code {completed.returncode}")
    return True


def known_host_fingerprint(data_dir: Path, target: AnsibleTarget, *, execute=run) -> str | None:
    """Return the SHA-256 fingerprint of the remembered target host key, if any."""
    fingerprints = known_host_fingerprints(data_dir, target, execute=execute)
    return fingerprints[0] if fingerprints else None


def known_host_fingerprints(data_dir: Path, target: AnsibleTarget, *, execute=run) -> tuple[str, ...]:
    """The SHA-256 fingerprints OpenSSH remembers for the target, one per key type."""
    known_hosts = Path(data_dir) / "ssh" / "known_hosts"
    if not known_hosts.is_file():
        return ()
    try:
        completed = execute(["ssh-keygen", "-F", target.known_hosts_name, "-f", str(known_hosts), "-l"])
    except OSError as exc:
        raise AnsibleError("could not read the known host fingerprint") from exc
    if completed.returncode != 0:
        return ()
    rows = (line.split() for line in (completed.stdout or "").splitlines())
    return tuple(fields[2] for fields in rows if len(fields) >= 3 and fields[2].startswith("SHA256:"))
