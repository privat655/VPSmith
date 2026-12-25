import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass

SCHEMA_VERSION = 2
InputValue = str | int | bool
SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
MAX_HOST_LENGTH = 253
MAX_PORT = 65535
SSH_PORT = 22
SSH_USER = re.compile(r"^[A-Za-z0-9_.-]+$")
# Input and secret ids become Ansible extra-vars, which override every other variable source.
VARIABLE_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
RESERVED_PREFIXES = ("ansible_", "vpsmith_")
RESERVED_IDS = frozenset(
    {
        "environment",
        "group_names",
        "groups",
        "hostvars",
        "inventory_dir",
        "inventory_file",
        "inventory_hostname",
        "inventory_hostname_short",
        "lookup",
        "omit",
        "play_hosts",
        "playbook_dir",
        "query",
        "role_name",
        "role_path",
    }
)


class ModelError(ValueError):
    """Persisted model data is invalid or unsupported."""


def variable_id(value: object, name: str, error: type[Exception] = ModelError) -> str:
    """A data key that can never set Ansible connection settings, magic variables or platform values.

    Package manifests and saved (also imported) project state share this one rule.
    """
    if not isinstance(value, str) or not VARIABLE_ID.fullmatch(value):
        raise error(f"{name} must match {VARIABLE_ID.pattern}")
    if value.startswith(RESERVED_PREFIXES) or value in RESERVED_IDS:
        raise error(f"{name} {value} is reserved")
    return value


def reject_unexpected_fields(raw: dict, fields: set[str], message: str, error: type[Exception] = ModelError) -> None:
    unexpected = set(raw) - fields
    if unexpected:
        raise error(f"{message}: {', '.join(sorted(unexpected))}")


def target_host(value: object, error: type[Exception] = ModelError) -> str:
    """A hostname or a plain IP address; saved (also imported) state and Ansible share this rule.

    IPv6 zone ids (``fe80::1%eth0``) are rejected: Python accepts any text after ``%``, and the
    host reaches Ansible and OpenSSH as a connection value.
    """
    if not isinstance(value, str) or not 0 < len(value) <= MAX_HOST_LENGTH:
        raise error("Host/IP fehlt oder ist zu lang.")
    labels = value.removesuffix(".").split(".")
    if not (_is_plain_ip_address(value) or all(HOST_LABEL.fullmatch(label) for label in labels)):
        raise error("Host/IP ist kein gültiger Hostname und keine IP-Adresse.")
    return value


def ssh_user(value: object, error: type[Exception] = ModelError) -> str:
    if not isinstance(value, str) or not SSH_USER.fullmatch(value):
        raise error("Der SSH-Benutzer enthält ungültige Zeichen.")
    return value


def is_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_PORT


@dataclass(frozen=True, slots=True)
class PackageRef:
    id: str
    version: str
    release_tag: str
    inputs: tuple[tuple[str, InputValue], ...] | Mapping[str, InputValue] = ()

    def __post_init__(self):
        _segment(self.id, "package id")
        _segment(self.version, "package version")
        expected_tag = f"vpsmith/{self.id}/{self.version}"
        if self.release_tag != expected_tag:
            raise ModelError(f"package release tag must be {expected_tag}")
        object.__setattr__(self, "inputs", _input_pairs(self.inputs))

    @classmethod
    def with_inputs(
        cls,
        package_id: str,
        version: str,
        release_tag: str,
        inputs: Mapping[str, InputValue],
    ) -> "PackageRef":
        return cls(id=package_id, version=version, release_tag=release_tag, inputs=inputs)

    @property
    def input_values(self) -> dict[str, InputValue]:
        return dict(self.inputs)

    @classmethod
    def from_dict(cls, raw: object) -> "PackageRef":
        if not isinstance(raw, dict):
            raise ModelError("package reference must be an object")
        reject_unexpected_fields(raw, {"id", "version", "release_tag", "inputs"}, "unexpected package reference fields")
        if not {"id", "version", "release_tag"} <= set(raw):
            raise ModelError("package reference requires id, version and release_tag")
        inputs = raw.get("inputs", {})
        if not isinstance(inputs, dict):
            raise ModelError("package reference inputs must be an object")
        return cls(
            id=raw["id"],
            version=raw["version"],
            release_tag=raw["release_tag"],
            inputs=inputs,
        )

    def to_dict(self) -> dict:
        raw = {"id": self.id, "version": self.version, "release_tag": self.release_tag}
        if self.inputs:
            raw["inputs"] = self.input_values
        return raw


@dataclass(frozen=True, slots=True)
class TargetState:
    host: str
    user: str = "vpsmith"
    port: int = SSH_PORT
    bootstrap_complete: bool = False
    desired_core: PackageRef | None = None
    core: PackageRef | None = None
    apps: tuple[PackageRef, ...] = ()

    def __post_init__(self):
        target_host(self.host)
        ssh_user(self.user)
        if not is_port(self.port):
            raise ModelError("SSH port must be an integer from 1 to 65535")
        if not isinstance(self.bootstrap_complete, bool):
            raise ModelError("bootstrap_complete must be boolean")
        _validate_apps(self.apps)
        _validate_optional_ref(self.core, "target core")
        _validate_optional_ref(self.desired_core, "target desired_core")

    @classmethod
    def from_dict(cls, raw: object) -> "TargetState":
        if not isinstance(raw, dict):
            raise ModelError("target must be an object or null")
        fields = {"host", "user", "port", "bootstrap_complete", "desired_core", "core", "apps"}
        reject_unexpected_fields(raw, fields, "unexpected target fields")
        if "host" not in raw:
            raise ModelError("target.host is required")
        core_raw = raw.get("core")
        desired_core_raw = raw.get("desired_core")
        apps_raw = raw.get("apps", [])
        if not isinstance(apps_raw, list):
            raise ModelError("target apps must be a list")
        return cls(
            host=raw["host"],
            user=raw.get("user", "vpsmith"),
            port=raw.get("port", SSH_PORT),
            bootstrap_complete=raw.get("bootstrap_complete", False),
            desired_core=(None if desired_core_raw is None else PackageRef.from_dict(desired_core_raw)),
            core=None if core_raw is None else PackageRef.from_dict(core_raw),
            apps=tuple(PackageRef.from_dict(item) for item in apps_raw),
        )

    def to_dict(self) -> dict:
        raw = {
            "host": self.host,
            "user": self.user,
            "port": self.port,
            "bootstrap_complete": self.bootstrap_complete,
        }
        if self.core is not None:
            raw["core"] = self.core.to_dict()
        if self.desired_core is not None:
            raw["desired_core"] = self.desired_core.to_dict()
        if self.apps:
            raw["apps"] = [item.to_dict() for item in self.apps]
        return raw


@dataclass(frozen=True, slots=True)
class GitSource:
    kind: str
    username: str | None = None
    repository: str | None = None

    def __post_init__(self):
        if self.kind == "local":
            if self.username is not None or self.repository is not None:
                raise ModelError("local Git source must not contain GitHub fields")
            return
        if self.kind != "github":
            raise ModelError(f"unsupported Git source kind: {self.kind!r}")
        _nonempty_string(self.username, "GitHub username")
        _nonempty_string(self.repository, "GitHub repository")

    @classmethod
    def from_dict(cls, raw: object) -> "GitSource":
        if not isinstance(raw, dict):
            raise ModelError("source must be an object or null")
        kind = raw.get("kind")
        if kind not in ("local", "github"):
            raise ModelError(f"unsupported Git source kind: {kind!r}")
        if kind == "local" and set(raw) != {"kind"}:
            raise ModelError("local source must contain only kind")
        if kind == "github" and set(raw) != {"kind", "username", "repository"}:
            raise ModelError("GitHub source must contain kind, username and repository")
        return cls(kind=kind, username=raw.get("username"), repository=raw.get("repository"))

    def to_dict(self) -> dict:
        if self.kind == "local":
            return {"kind": "local"}
        return {"kind": "github", "username": self.username, "repository": self.repository}


@dataclass(frozen=True, slots=True)
class State:
    project_name: str
    schema: int = SCHEMA_VERSION
    source: GitSource | None = None
    target: TargetState | None = None

    def __post_init__(self):
        _nonempty_string(self.project_name, "project name")

    @classmethod
    def from_dict(cls, raw: object) -> "State":
        if not isinstance(raw, dict):
            raise ModelError("state root must be an object")
        if raw.get("schema") != SCHEMA_VERSION:
            raise ModelError(f"unsupported state schema: {raw.get('schema')!r}")
        reject_unexpected_fields(raw, {"schema", "project_name", "source", "target"}, "unexpected state fields")
        if "project_name" not in raw:
            raise ModelError("project_name is required")
        source_raw = raw.get("source")
        target_raw = raw.get("target")
        target = None if target_raw is None else TargetState.from_dict(target_raw)
        source = None if source_raw is None else GitSource.from_dict(source_raw)
        return cls(schema=SCHEMA_VERSION, project_name=raw["project_name"], source=source, target=target)

    def to_dict(self) -> dict:
        if self.schema != SCHEMA_VERSION:
            raise ModelError(f"unsupported state schema: {self.schema!r}")
        return {
            "schema": SCHEMA_VERSION,
            "project_name": self.project_name,
            "source": None if self.source is None else self.source.to_dict(),
            "target": None if self.target is None else self.target.to_dict(),
        }


def _nonempty_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelError(f"{name} must be a non-empty string")
    return value


def _segment(value: object, name: str) -> str:
    text = _nonempty_string(value, name)
    if not SEGMENT.fullmatch(text) or text in {".", ".."}:
        raise ModelError(f"{name} must be a safe path segment")
    return text


def _is_plain_ip_address(value: str) -> bool:
    if "%" in value:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _input_pairs(inputs: object) -> tuple[tuple[str, InputValue], ...]:
    items = inputs.items() if isinstance(inputs, Mapping) else inputs
    pairs: dict[str, InputValue] = {}
    try:
        for item in items:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ModelError("package inputs must contain key/value pairs")
            key, value = item
            variable_id(key, "input id")
            if key in pairs:
                raise ModelError(f"duplicate package input: {key}")
            if type(value) not in {str, int, bool}:
                raise ModelError(f"package input {key} must be string, integer or boolean")
            pairs[key] = value
    except TypeError as exc:
        raise ModelError("package inputs must be an object or key/value pairs") from exc
    return tuple(sorted(pairs.items()))


def _validate_apps(apps: object) -> None:
    if not isinstance(apps, tuple) or not all(isinstance(item, PackageRef) for item in apps):
        raise ModelError("target apps must be package references")
    if len({item.id for item in apps}) != len(apps):
        raise ModelError("target apps must have unique package ids")


def _validate_optional_ref(value: object, name: str) -> None:
    if value is not None and not isinstance(value, PackageRef):
        raise ModelError(f"{name} must be a package reference")
