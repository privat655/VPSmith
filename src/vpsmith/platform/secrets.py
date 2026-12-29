import json
import os
import secrets
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path

from .files import replace_durably, sync_directory
from .tools import run

# A secret of the project itself. `None` in place of the package id selects it.
GITHUB_PAT_SECRET = "__vpsmith_github_pat"


class SecretsError(RuntimeError):
    """Secret material cannot be prepared safely for an operation."""


def _key(package_id: str | None, secret_id: str) -> str:
    """The key of a value in `secrets.age`. Each package has its own values: two packages can use the same secret id."""
    return secret_id if package_id is None else f"{package_id}/{secret_id}"


def load_secrets(data_dir: Path, package_id: str | None, requested_ids, *, execute=run) -> dict[str, str]:
    requested = tuple(dict.fromkeys(requested_ids))
    if not requested:
        return {}
    raw = _load_secret_map(Path(data_dir), execute=execute)
    result = {}
    for secret_id in requested:
        value = raw.get(_key(package_id, secret_id))
        if not isinstance(value, str):
            raise SecretsError(f"missing secret value for {secret_id}")
        result[secret_id] = value
    return result


def load_optional_secrets(data_dir: Path, package_id: str | None, requested_ids, *, execute=run) -> dict[str, str]:
    requested = tuple(dict.fromkeys(requested_ids))
    if not requested or not (Path(data_dir) / "secrets.age").exists():
        return {}
    raw = _load_secret_map(Path(data_dir), execute=execute)
    found = {secret_id: raw.get(_key(package_id, secret_id)) for secret_id in requested}
    return {secret_id: value for secret_id, value in found.items() if isinstance(value, str)}


def local_age_recipient(data_dir: Path, *, execute=run) -> str:
    identity = Path(data_dir) / "age" / "identity.txt"
    return _derive_recipient(identity, execute=execute)


def ensure_local_age_identity(data_dir: Path, *, execute=run) -> Path:
    data_dir = Path(data_dir)
    identity = data_dir / "age" / "identity.txt"
    encrypted = data_dir / "secrets.age"
    try:
        if identity.exists():
            _derive_recipient(identity, execute=execute)
            os.chmod(identity, 0o600)
            return identity
        if encrypted.exists():
            raise SecretsError("secrets.age exists without a local age identity")
        with _generated_identity(identity.parent, execute=execute) as generated:
            _link_identity(generated, identity, encrypted, execute=execute)
        return identity
    except OSError as exc:
        raise SecretsError("could not provision local age identity") from exc


@contextmanager
def _generated_identity(age_dir: Path, *, execute):
    age_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".identity-", dir=age_dir)
    os.close(fd)
    generated = Path(temporary)
    generated.unlink()
    try:
        completed = execute(["age-keygen", "-o", str(generated)])
        if completed.returncode != 0 or not generated.is_file():
            raise SecretsError("could not generate local age identity")
        os.chmod(generated, 0o600)
        _derive_recipient(generated, execute=execute)
        with generated.open("rb") as handle:
            os.fsync(handle.fileno())
        yield generated
    finally:
        generated.unlink(missing_ok=True)


def _link_identity(generated: Path, identity: Path, encrypted: Path, *, execute) -> None:
    if encrypted.exists() and not identity.exists():
        raise SecretsError("secrets.age exists without a local age identity")
    try:
        os.link(generated, identity)
    except FileExistsError:
        _derive_recipient(identity, execute=execute)
    os.chmod(identity, 0o600)
    sync_directory(identity.parent)


def check_secret_values(supplied: dict[str, str]) -> None:
    """Secret values are non-empty single-line strings; checked before Studio holds or stores them."""
    if not _is_string_map(supplied):
        raise SecretsError("secret values must be a string map")
    if not all(_is_non_empty_single_line(value) for value in supplied.values()):
        raise SecretsError("secret values must be non-empty single-line strings")


def _is_string_map(raw: object) -> bool:
    return isinstance(raw, dict) and all(isinstance(key, str) and isinstance(value, str) for key, value in raw.items())


def _is_non_empty_single_line(value: str) -> bool:
    return bool(value) and not any(character in value for character in "\n\r\x00")


def merge_secret_values(data_dir: Path, package_id: str | None, values: dict[str, str], *, execute=run) -> None:
    """Persist the values. The other values of the project stay as they are."""
    check_secret_values(values)
    data_dir = Path(data_dir)
    stored = _load_secret_map(data_dir, execute=execute) if (data_dir / "secrets.age").exists() else {}
    wanted = stored | {_key(package_id, secret_id): value for secret_id, value in values.items()}
    if wanted != stored:
        _write_secret_map(data_dir, wanted, execute=execute)


def generate_missing_secrets(data_dir: Path, package_id: str, secret_ids, *, execute=run) -> None:
    """Make a random value for each of the secrets that the project does not have yet."""
    secret_ids = tuple(secret_ids)
    stored = load_optional_secrets(data_dir, package_id, secret_ids, execute=execute)
    fresh = {secret_id: secrets.token_urlsafe(32) for secret_id in secret_ids if secret_id not in stored}
    if fresh:
        merge_secret_values(data_dir, package_id, fresh, execute=execute)


def split_secret_values(data_dir: Path, declared: Mapping[str, Iterable[str]], *, execute=run) -> None:
    """Give each package of `declared` its own copy of the values that the project kept by the secret id alone.

    A value that no package declares stays as it is: the GitHub token, or a value of a release that is gone.
    """
    data_dir = Path(data_dir)
    if not (data_dir / "secrets.age").exists():
        return
    stored = _load_secret_map(data_dir, execute=execute)
    owners = [
        (package_id, secret_id) for package_id, ids in declared.items() for secret_id in ids if secret_id in stored
    ]
    if owners:
        copies = {_key(*owner): stored[owner[1]] for owner in owners}
        moved = {secret_id for _package_id, secret_id in owners}
        kept = {key: value for key, value in stored.items() if key not in moved}
        _write_secret_map(data_dir, kept | copies, execute=execute)


def delete_secret_values(data_dir: Path, package_id: str | None, secret_ids, *, execute=run) -> None:
    secret_ids = tuple(dict.fromkeys(secret_ids))
    if not secret_ids:
        return
    data_dir = Path(data_dir)
    if not (data_dir / "secrets.age").exists():
        return
    current = _load_secret_map(data_dir, execute=execute)
    for secret_id in secret_ids:
        current.pop(_key(package_id, secret_id), None)
    _write_secret_map(data_dir, current, execute=execute)


def _write_secret_map(data_dir: Path, values: dict[str, str], *, execute=run) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    recipient = local_age_recipient(data_dir, execute=execute)
    fd, temporary = tempfile.mkstemp(prefix="vpsmith-secrets-", suffix=".json", dir=data_dir)
    plain = Path(temporary)
    encrypted = data_dir / ".secrets.age.new"
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            completed = execute(["age", "--recipient", recipient, "--output", str(encrypted), str(plain)])
        except OSError as exc:
            raise SecretsError("could not encrypt secrets.age") from exc
        if completed.returncode != 0:
            raise SecretsError("could not encrypt secrets.age")
        replace_durably(encrypted, data_dir / "secrets.age")
    finally:
        plain.unlink(missing_ok=True)
        encrypted.unlink(missing_ok=True)


def redact_output(text: str, secrets_map: dict[str, str]) -> tuple[str, bool]:
    redacted = text or ""
    leaked = False
    # Ansible prints task results as JSON: a value with quotes, backslashes or non-ASCII appears escaped.
    forms = (
        form
        for value in secrets_map.values()
        if value
        for form in (value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1])
    )
    values = sorted(set(forms), key=len, reverse=True)
    for value in values:
        if value in redacted:
            leaked = True
            redacted = redacted.replace(value, "[REDACTED]")
    return redacted, leaked


@contextmanager
def temporary_vars(data_dir: Path, inputs: dict, secrets_map: dict):
    overlap = set(inputs) & set(secrets_map)
    if overlap:
        raise SecretsError(f"input and secret ids overlap: {', '.join(sorted(overlap))}")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ansible-vars-", suffix=".yml", dir=data_dir)
    path = Path(temporary)
    try:
        os.fchmod(fd, 0o600)
        payload = dict(inputs)
        payload.update(secrets_map)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_unsafe_vars_yaml(payload))
            handle.flush()
            os.fsync(handle.fileno())
        yield path
    finally:
        path.unlink(missing_ok=True)


def _unsafe_vars_yaml(payload: dict) -> str:
    """One ``!unsafe`` mapping: Ansible templates none of its strings and keeps each value's type.

    Ansible re-resolves a tagged scalar as if it were unquoted, so ``!unsafe "123456789012"`` became
    an integer and ``"0x1F"``, ``"true"`` or ``"2026-10-18"`` changed value. Values nested in a
    tagged mapping keep the type their JSON quoting gives them.
    """
    for key, value in payload.items():
        if not isinstance(key, str):
            raise SecretsError("Ansible variable names must be strings")
        _check_variable_type(key, value)
    return "!unsafe " + json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"


def _check_variable_type(key: str, value: object) -> None:
    if type(value) in {str, int, bool}:
        return
    if type(value) is list and key.startswith("vpsmith_"):
        for item in value:
            _check_variable_type(key + "[]", item)
        return
    raise SecretsError(f"unsupported Ansible variable type for {key}")


def _load_secret_map(data_dir: Path, *, execute=run) -> dict[str, str]:
    identity = data_dir / "age" / "identity.txt"
    encrypted = data_dir / "secrets.age"
    try:
        completed = execute(["age", "--decrypt", "--identity", str(identity), str(encrypted)])
    except OSError as exc:
        raise SecretsError("could not decrypt secrets.age") from exc
    if completed.returncode != 0:
        raise SecretsError(f"could not decrypt secrets.age (exit {completed.returncode})")
    try:
        raw = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise SecretsError("decrypted secrets.age is not valid JSON") from exc
    if not _is_string_map(raw):
        raise SecretsError("decrypted secrets.age must contain a string object")
    return raw


def _derive_recipient(identity: Path, *, execute=run) -> str:
    if not identity.is_file():
        raise SecretsError("local age identity is missing or invalid")
    try:
        completed = execute(["age-keygen", "-y", str(identity)])
    except OSError as exc:
        raise SecretsError("could not derive local age recipient") from exc
    recipient = (completed.stdout or "").strip()
    if completed.returncode != 0 or not recipient.startswith("age1"):
        raise SecretsError("could not derive local age recipient")
    return recipient
