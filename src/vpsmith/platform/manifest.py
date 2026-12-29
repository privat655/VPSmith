"""Package contract: module.yaml parsing, required files and input validation."""

import os
import re
import shutil
from dataclasses import dataclass
from itertools import product
from pathlib import Path, PurePosixPath

import yaml

from .checks import reject_unexpected_fields, variable_id
from .migrations import PACKAGE_STEPS, FormatError, upgrade_document

PACKAGE_SCHEMA = 1
SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
COMMON_FIELDS = {
    "schema",
    "id",
    "kind",
    "version",
    "display_name",
    "inputs",
    "secrets",
    "persistent_paths",
}
INPUT_FIELDS = {"id", "type", "required", "default", "choices", "pattern", "label", "help"}
SECRET_FIELDS = {"id", "source", "pattern", "label", "help"}
INPUT_VALUE_TYPES = {"string": str, "integer": int, "boolean": bool, "choice": str}
INPUT_TYPES = set(INPUT_VALUE_TYPES)
SECRET_SOURCES = {"generated", "user"}
# Restore and remove delete a declared path as root together with everything below it, so it must be
# one service's own data directory below a data root, never a home, system or shared state directory.
DATA_ROOTS = tuple(PurePosixPath(root) for root in ("/srv", "/opt", "/var/lib"))
# Shared directories as a whole; one service's own directory below them (for example one volume) qualifies.
SHARED_DATA_PATHS = {
    "/srv/vpsmith",
    "/var/lib/containers",
    "/var/lib/containers/storage",
    "/var/lib/containers/storage/volumes",
    "/var/lib/docker",
    "/var/lib/docker/volumes",
}
# System state trees: nothing in them belongs to one service.
SYSTEM_STATE_ROOTS = tuple(
    PurePosixPath(root)
    for root in ("/var/lib/apt", "/var/lib/cloud", "/var/lib/dpkg", "/var/lib/snapd", "/var/lib/systemd")
)


class PackageError(ValueError):
    """A module package violates the platform contract."""


@dataclass(frozen=True, slots=True)
class InputSpec:
    id: str
    type: str
    required: bool
    default: object = None
    choices: tuple[object, ...] = ()
    label: str | None = None
    help: str | None = None
    pattern: str | None = None  # the regular expression that the whole text of the form must match

    def validate_value(self, value: object) -> None:
        valid = type(value) is INPUT_VALUE_TYPES.get(self.type) and (self.type != "choice" or value in self.choices)
        if not valid:
            raise PackageError(f"input {self.id} value or default does not match type {self.type}")


@dataclass(frozen=True, slots=True)
class SecretSpec:
    id: str
    source: str
    label: str | None = None
    help: str | None = None
    pattern: str | None = None  # as for an input


@dataclass(frozen=True, slots=True)
class ModulePackage:
    path: Path
    id: str
    kind: str
    version: str
    display_name: str
    inputs: tuple[InputSpec, ...]
    secrets: tuple[SecretSpec, ...]
    persistent_paths: tuple[str, ...]
    backup_artifact_paths: tuple[str, ...] = ()
    platform: dict[str, str] | None = None
    core: str | None = None
    requires: tuple[str, ...] = ()
    release_tag: str | None = None
    release_commit: str | None = None


def load_package(source: Path) -> ModulePackage:
    root = Path(source)
    if not root.is_dir():
        raise PackageError(f"package directory does not exist: {root}")
    _validate_symlinks(root)
    manifest_path = root / "module.yaml"
    if not manifest_path.is_file():
        raise PackageError(f"missing package manifest: {manifest_path}")
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PackageError(f"invalid module.yaml: {exc}") from exc
    package = _parse_manifest(root, raw)
    _validate_required_files(package)
    return package


def working_packages(repo: Path) -> tuple[ModulePackage, ...]:
    return discover_packages(Path(repo) / "packages")


def adopt_example(source: Path, repo: Path) -> ModulePackage:
    package = load_package(source)
    packages_root = Path(repo) / "packages"
    destination = packages_root / package.id
    if destination.exists():
        raise PackageError(f"package {package.id} already exists in the project repository")
    check_persistent_overlaps(package, packages_root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(package.path, destination, symlinks=True)
    except OSError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return load_package(destination)


@dataclass(frozen=True, slots=True)
class InvalidPackage:
    package_id: str
    error: str


def scan_packages(root: Path) -> tuple[tuple[ModulePackage, ...], tuple[InvalidPackage, ...]]:
    root = Path(root)
    if not root.is_dir():
        return (), ()
    valid, invalid = [], []
    try:
        children = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return (), ()
    for child in children:
        if not child.is_dir():
            continue
        try:
            if child.is_symlink():
                raise PackageError("package directory must not be a symbolic link")
            package = load_package(child)
            if package.id != child.name:
                raise PackageError("package id must match its directory name")
            valid.append(package)
        except (PackageError, OSError) as exc:
            invalid.append(InvalidPackage(child.name, str(exc)))
    return tuple(valid), tuple(invalid)


def discover_packages(root: Path) -> tuple[ModulePackage, ...]:
    return scan_packages(root)[0]


def required_files(kind: str | None) -> tuple[str, ...]:
    files = ["module.yaml", "ansible/apply.yml", "ansible/validate.yml"]
    if kind == "app":
        return (*files, "ansible/remove.yml")
    if kind == "core":
        return (*files, "cloud-init.yaml.j2")
    return (*files, "ansible/remove.yml", "cloud-init.yaml.j2")


def _parse_manifest(root: Path, raw: object) -> ModulePackage:
    raw = _current_manifest(raw)
    kind = _package_kind(raw)
    _check_manifest_fields(raw, kind)

    package_id = segment(raw["id"], "package id")
    version = segment(raw["version"], "package version")
    display_name = _text(raw["display_name"], "display_name")
    inputs = _parse_inputs(raw["inputs"])
    secrets = _parse_secrets(raw["secrets"])
    persistent_paths = _parse_persistent_paths(raw["persistent_paths"])
    backup_artifact_paths = _parse_persistent_paths(raw.get("backup_artifact_paths", []))

    if kind == "core":
        platform = _parse_platform(raw.get("platform"))
        core = None
        requires = ()
    else:
        core = _text(raw.get("core"), "app core")
        requires = _string_list(raw.get("requires"), "requires")
        platform = None

    return ModulePackage(
        path=root,
        id=package_id,
        kind=kind,
        version=version,
        display_name=display_name,
        inputs=inputs,
        secrets=secrets,
        persistent_paths=persistent_paths,
        backup_artifact_paths=backup_artifact_paths,
        platform=platform,
        core=core,
        requires=requires,
    )


def _current_manifest(raw: object) -> dict:
    try:
        raw = upgrade_document(raw, PACKAGE_SCHEMA, PACKAGE_STEPS, "module.yaml")
    except FormatError as exc:
        raise PackageError(str(exc)) from exc
    if not isinstance(raw, dict):
        raise PackageError("module.yaml must contain an object")
    schema = raw.get("schema")
    if schema != PACKAGE_SCHEMA:
        raise PackageError(f"unsupported package schema: {schema!r}")
    return raw


def _package_kind(raw: dict) -> str:
    kind = raw.get("kind")
    if kind not in {"core", "app"}:
        raise PackageError("package kind must be core or app")
    return kind


def _check_manifest_fields(raw: dict, kind: str) -> None:
    allowed = COMMON_FIELDS | {"backup_artifact_paths"} | ({"platform"} if kind == "core" else {"core", "requires"})
    _reject_unknown_fields(raw, allowed, "unexpected module.yaml fields")
    missing = COMMON_FIELDS - set(raw)
    if missing:
        raise PackageError(f"missing module.yaml fields: {', '.join(sorted(missing))}")


def _reject_unknown_fields(raw: dict, known: set[str], message: str) -> None:
    """A field that this Studio does not know: a wrong name, or a package that was written for a newer Studio."""
    try:
        reject_unexpected_fields(raw, known, message, PackageError)
    except PackageError as exc:
        raise PackageError(
            f"{exc}. Update Studio if the package needs a newer version, else correct the name."
        ) from None


def _parse_inputs(raw: object) -> tuple[InputSpec, ...]:
    if not isinstance(raw, list):
        raise PackageError("inputs must be a list")
    result = []
    seen = set()
    for item in raw:
        input_id = _input_id(item)
        if input_id in seen:
            raise PackageError(f"duplicate input id: {input_id}")
        seen.add(input_id)
        result.append(_parse_input(input_id, item))
    return tuple(result)


def _input_id(item: object) -> str:
    if not isinstance(item, dict):
        raise PackageError("each input must be an object")
    _reject_unknown_fields(item, INPUT_FIELDS, "unexpected input fields")
    if not {"id", "type"} <= set(item):
        raise PackageError("each input requires id and type")
    return _variable_id(item["id"], "input id")


def _parse_input(input_id: str, item: dict) -> InputSpec:
    input_type = item["type"]
    if input_type not in INPUT_TYPES:
        raise PackageError(f"invalid input type: {input_type!r}")
    required = item.get("required", False)
    if not isinstance(required, bool):
        raise PackageError(f"input {input_id} required must be boolean")
    choices = item.get("choices", [])
    if not isinstance(choices, list):
        raise PackageError(f"input {input_id} choices must be a list")
    spec = InputSpec(
        id=input_id,
        type=input_type,
        required=required,
        default=item.get("default"),
        choices=tuple(choices),
        label=_optional_text(item.get("label"), f"input {input_id} label"),
        help=_optional_text(item.get("help"), f"input {input_id} help"),
        pattern=_pattern(item.get("pattern"), f"input {input_id}", allowed=input_type == "string"),
    )
    _check_choices(spec)
    if spec.default is not None:
        spec.validate_value(spec.default)
        if spec.default and not matches(spec, spec.default):
            raise PackageError(f"input {input_id} default does not match its pattern")
    return spec


def _pattern(value: object, name: str, *, allowed: bool) -> str | None:
    if value is None:
        return None
    if not allowed:
        raise PackageError(f"{name} pattern is only allowed for string inputs and user secrets")
    pattern = _text(value, f"{name} pattern")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise PackageError(f"{name} pattern is not a valid regular expression: {exc}") from exc
    return pattern


def matches(spec: InputSpec | SecretSpec, value: str) -> bool:
    """True if a text for the form field fits. Studio tells a wrong value there, before it changes anything."""
    return spec.pattern is None or re.fullmatch(spec.pattern, value) is not None


def _check_choices(spec: InputSpec) -> None:
    if spec.type != "choice" and spec.choices:
        raise PackageError(f"input {spec.id} choices are only allowed for choice inputs")
    if spec.type == "choice" and not spec.choices:
        raise PackageError(f"input {spec.id} choices must not be empty")
    if any(type(choice) is not str for choice in spec.choices):
        raise PackageError(f"input {spec.id} choices must be strings")


def _parse_secrets(raw: object) -> tuple[SecretSpec, ...]:
    if not isinstance(raw, list):
        raise PackageError("secrets must be a list")
    result = []
    seen = set()
    for item in raw:
        secret_id = _secret_id(item)
        if secret_id in seen:
            raise PackageError(f"duplicate secret id: {secret_id}")
        seen.add(secret_id)
        source = item["source"]
        if source not in SECRET_SOURCES:
            raise PackageError(f"invalid secret source: {source!r}")
        result.append(
            SecretSpec(
                id=secret_id,
                source=source,
                label=_optional_text(item.get("label"), f"secret {secret_id} label"),
                help=_optional_text(item.get("help"), f"secret {secret_id} help"),
                pattern=_pattern(item.get("pattern"), f"secret {secret_id}", allowed=source == "user"),
            )
        )
    return tuple(result)


def _secret_id(item: object) -> str:
    if not isinstance(item, dict):
        raise PackageError("each secret must be an object")
    _reject_unknown_fields(item, SECRET_FIELDS, "unexpected secret fields")
    if not {"id", "source"} <= set(item):
        raise PackageError("each secret requires id and source")
    return _variable_id(item["id"], "secret id")


def _variable_id(value: object, name: str) -> str:
    return variable_id(value, name, PackageError)


def _parse_platform(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw) != {"os", "release", "arch"}:
        raise PackageError("core platform must contain exactly os, release and arch")
    return {key: _text(raw[key], f"platform {key}") for key in ("os", "release", "arch")}


def _parse_persistent_paths(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise PackageError("persistent_paths must be a list")
    result = []
    for value in raw:
        _check_persistent_path(value)
        if value in result:
            raise PackageError(f"duplicate persistent path: {value}")
        result.append(value)
    return tuple(result)


def _check_persistent_path(value: object) -> None:
    if not isinstance(value, str) or not value.startswith("/"):
        raise PackageError(f"persistent path must be absolute: {value!r}")
    if not _is_canonical(value):
        raise PackageError(f"persistent path is not canonical: {value!r}")
    if not _is_service_directory(value):
        raise PackageError(f"persistent path must be a service directory below /srv, /opt or /var/lib: {value!r}")


def _is_canonical(value: str) -> bool:
    path = PurePosixPath(value)
    return not value.startswith("//") and ".." not in path.parts and path.as_posix() == value


def _is_service_directory(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        any(root in path.parents for root in DATA_ROOTS)
        and value not in SHARED_DATA_PATHS
        and not any(path.is_relative_to(root) for root in SYSTEM_STATE_ROOTS)
    )


def _validate_required_files(package: ModulePackage) -> None:
    missing = [relative for relative in required_files(package.kind) if not (package.path / relative).is_file()]
    if missing:
        raise PackageError(f"package requires {missing[0]}")
    if package.kind == "app" and (package.path / "cloud-init.yaml.j2").exists():
        raise PackageError("cloud-init.yaml.j2 is only allowed for core packages")
    has_backup = (package.path / "ansible/backup.yml").is_file()
    if bool(package.backup_artifact_paths) != has_backup:
        raise PackageError("ansible/backup.yml and backup_artifact_paths must be declared together")


def _validate_symlinks(root: Path) -> None:
    resolved_root = root.resolve()
    for path in root.rglob("*"):
        if not path.is_symlink():
            continue
        if Path(os.readlink(path)).is_absolute():
            raise PackageError(f"package symlink must be relative: {path}")
        try:
            resolved = path.resolve(strict=False)
            resolved.relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise PackageError(f"symlink escapes package directory: {path}") from exc


def check_persistent_overlaps(package: ModulePackage, packages_root: Path) -> None:
    # An invalid draft blocks nothing: it is checked when it is released, installs check installed releases.
    others = [other for other in discover_packages(packages_root) if other.id != package.id]
    for other in others:
        for candidate, existing in product(package.persistent_paths, other.persistent_paths):
            if paths_overlap(candidate, existing):
                raise PackageError(f"persistent path overlap: {candidate} conflicts with {other.id}:{existing}")


def paths_overlap(left: str, right: str) -> bool:
    left_path = PurePosixPath(left)
    right_path = PurePosixPath(right)
    return left_path == right_path or left_path in right_path.parents or right_path in left_path.parents


def _string_list(raw: object, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise PackageError(f"{name} must be a list")
    return tuple(_text(item, name) for item in raw)


def segment(value: object, name: str) -> str:
    text = _text(value, name)
    if not SEGMENT.fullmatch(text) or text in {".", ".."}:
        raise PackageError(f"{name} must be a safe path segment")
    return text


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackageError(f"{name} must be a non-empty string")
    return value


def _optional_text(value: object, name: str) -> str | None:
    if value is None:
        return None
    return _text(value, name)


def resolve_inputs(package: ModulePackage, supplied: dict, previous: dict) -> dict:
    unknown = set(supplied) - {spec.id for spec in package.inputs}
    if unknown:
        raise PackageError(f"unknown input for {package.id}: {', '.join(sorted(unknown))}")
    resolved = {}
    for spec in package.inputs:
        # A supplied None is an emptied form field: the saved value no longer applies.
        value = supplied[spec.id] if spec.id in supplied else previous.get(spec.id)
        if value is None:
            if spec.default is not None:
                value = spec.default
            elif spec.required:
                raise PackageError(f"required input {spec.id} is missing for {package.id}")
            else:
                continue
        spec.validate_value(value)
        resolved[spec.id] = value
    return resolved
