import base64
import hashlib
import os
import re
from pathlib import Path

from jinja2 import Environment, StrictUndefined, TemplateError

from .tools import run

CLOUD_INIT_LIMIT = 16 * 1024
PUBLIC_KEY = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+={0,2}(?: [^\r\n]+)?$")
# Ordered: the Cloud-init verdict wins over transport noise, and the PLAY RECAP counter
# ``unreachable=0`` is no evidence of an unreachable target.
BOOTSTRAP_CLASSES = (
    ("host_key", (re.compile(r"host key (verification failed|has changed|changed)"),)),
    ("cloud_init_running", (re.compile(r"status=running|\"status\": \"running\""),)),
    ("cloud_init_failed", (re.compile(r"not in a clean done state|status=error|\"status\": \"error\""),)),
    ("python_missing", (re.compile(r"python3: (command )?not found|interpreter discovery"),)),
    ("sudo_password", (re.compile(r"a password is required|interactive authentication is required"),)),
    ("auth", (re.compile(r"permission denied"),)),
    (
        "unreachable",
        (
            re.compile(r"could not resolve|connection refused|connection timed out|failed to connect"),
            re.compile(r"unreachable!|unreachable=[1-9]"),
        ),
    ),
)
# Connection failures of any target run, from OpenSSH's and Ansible's connection messages only: a task's own
# "Connection refused" (a service is down) or "Permission denied" (a file) is the package's business.
TRANSPORT_CLASSES = (
    ("host_key", re.compile(r"host key verification failed|remote host identification has changed")),
    ("auth", re.compile(r"permission denied \((publickey|password|keyboard-interactive)")),
    ("sudo_password", re.compile(r"sudo: (a password|interactive authentication) is required|missing sudo password")),
    ("unreachable", re.compile(r"unreachable!|unreachable=[1-9]")),
)
BOOTSTRAP_HINTS = {
    "host_key": "The host key changed. Compare the fingerprint at the provider. If the change is expected, reset the host key.",
    "auth": "SSH access denied. Check the SSH user and that the server has the public key of this project.",
    "unreachable": "Server not reachable. Check the address, the SSH port and the firewall at the provider.",
    "cloud_init_running": "Cloud-init is still running. Wait a few minutes and check again.",
    "cloud_init_failed": "Cloud-init failed. Look at the provider console, correct the cause and check again.",
    "python_missing": "Python 3 is missing on the server. Choose another image or install Python 3.",
    "sudo_password": "sudo asks for a password. The SSH user needs sudo without a password (NOPASSWD).",
    "unknown": "Unknown cause. Read the log of the connection check.",
}


class BootstrapError(RuntimeError):
    pass


def classify_bootstrap(output: str) -> str:
    lower = (output or "").lower()
    return next(
        (kind for kind, markers in BOOTSTRAP_CLASSES if any(marker.search(lower) for marker in markers)), "unknown"
    )


def classify_failure(output: str) -> str | None:
    """The connection failure behind a failed target run, if it is one; its hint is in ``BOOTSTRAP_HINTS``."""
    lower = (output or "").lower()
    return next((kind for kind, marker in TRANSPORT_CLASSES if marker.search(lower)), None)


def ensure_ssh_keypair(data_dir: Path, *, execute=run) -> tuple[Path, Path]:
    ssh_dir = Path(data_dir) / "ssh"
    private_key = ssh_dir / "id_ed25519"
    public_key = ssh_dir / "id_ed25519.pub"
    if private_key.exists() or public_key.exists():
        if private_key.is_file() and public_key.is_file():
            os.chmod(private_key, 0o600)
            return private_key, public_key
        raise BootstrapError("SSH keypair is incomplete; refusing to overwrite existing key material")
    return generate_ssh_keypair(ssh_dir, execute=execute)


def generate_ssh_keypair(directory: Path, *, execute=run) -> tuple[Path, Path]:
    """A new ed25519 key pair without passphrase, ``id_ed25519`` and ``id_ed25519.pub`` in ``directory``."""
    private_key, public_key = Path(directory) / "id_ed25519", Path(directory) / "id_ed25519.pub"
    Path(directory).mkdir(parents=True, exist_ok=True)
    # Without a comment of its own, ssh-keygen writes the user and the host name of this computer onto the server.
    argv = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vpsmith", "-f", str(private_key)]
    try:
        result = execute(argv)
    except OSError as exc:
        raise BootstrapError("could not generate SSH keypair") from exc
    if result.returncode != 0:
        raise BootstrapError(f"ssh-keygen failed with exit code {result.returncode}: {result.stderr.strip()}")
    if not private_key.is_file() or not public_key.is_file():
        raise BootstrapError("ssh-keygen did not create the expected keypair")
    os.chmod(private_key, 0o600)
    return private_key, public_key


def public_key_fingerprint(public_key: str) -> str:
    """The SHA-256 fingerprint OpenSSH shows for a public key line (``ssh-keygen -l``)."""
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def render_cloud_init(package, *, ssh_public_key: str, values: dict[str, object] | None = None) -> str:
    if getattr(package, "kind", None) != "core":
        raise BootstrapError("cloud-init can only be rendered from a core package")
    if not isinstance(ssh_public_key, str) or not PUBLIC_KEY.fullmatch(ssh_public_key.strip()):
        raise BootstrapError("SSH public key must be an Ed25519 public key")
    template_path = Path(package.path) / "cloud-init.yaml.j2"
    if not template_path.is_file():
        raise BootstrapError(f"core package is missing cloud-init template: {template_path}")
    rendered = _render(template_path, _template_values(values, ssh_public_key.strip()))
    size = len(rendered.encode("utf-8"))
    if size >= CLOUD_INIT_LIMIT:
        raise BootstrapError(f"rendered cloud-init is {size} bytes; limit is less than {CLOUD_INIT_LIMIT} bytes")
    return rendered


def _template_values(values: dict[str, object] | None, ssh_public_key: str) -> dict[str, object]:
    context = dict(values or {})
    if "ssh_public_key" in context:
        raise BootstrapError("ssh_public_key is reserved by VPSmith")
    context["ssh_public_key"] = ssh_public_key
    return context


def _render(template_path: Path, context: dict[str, object]) -> str:
    try:
        template = Environment(
            autoescape=False,
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        ).from_string(template_path.read_text(encoding="utf-8"))
        return template.render(context)
    except (OSError, UnicodeDecodeError, TemplateError) as exc:
        raise BootstrapError(f"failed to render cloud-init template {template_path}: {exc}") from exc
