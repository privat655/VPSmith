"""The checks of values that the project state, package manifests and the connection to the target share."""

import ipaddress
import re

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


def exact_fields(raw: object, fields: set[str], name: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ModelError(f"{name} must have exactly the fields {', '.join(sorted(fields))}")
    return raw


def string_tuple(raw: object, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ModelError(f"{name} must be a list of strings")
    return tuple(dict.fromkeys(raw))


def whole_number(value: object, name: str, lowest: int, highest: int) -> None:
    if type(value) is not int or not lowest <= value <= highest:
        raise ModelError(f"{name} must be a number from {lowest} to {highest}.")


def nonempty_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelError(f"{name} must be a non-empty string")
    return value


def target_host(value: object, error: type[Exception] = ModelError) -> str:
    """A hostname or a plain IP address; saved (also imported) state and Ansible share this rule.

    IPv6 zone ids (``fe80::1%eth0``) are rejected: Python accepts any text after ``%``, and the
    host reaches Ansible and OpenSSH as a connection value.
    """
    if not isinstance(value, str) or not 0 < len(value) <= MAX_HOST_LENGTH:
        raise error("The address is missing or too long.")
    labels = value.removesuffix(".").split(".")
    if not (is_ip_address(value) or all(HOST_LABEL.fullmatch(label) for label in labels)):
        raise error("The address is not a valid host name or IP address.")
    return value


def ssh_user(value: object, error: type[Exception] = ModelError) -> str:
    if not isinstance(value, str) or not SSH_USER.fullmatch(value):
        raise error("The SSH user has invalid characters.")
    return value


def is_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_PORT


def is_ip_address(value: str) -> bool:
    if "%" in value:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True
