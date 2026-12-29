"""Format versions of persisted data and the steps that upgrade what earlier VPSmith versions wrote.

Studio reads everything a VPSmith version since 1.0.0 wrote. A format change raises
its version and adds the step from the previous one; steps stay until the administrator explicitly
drops a format. The project inside a container or exported project file is upgraded on disk when it is opened; the
immutable documents (snapshot manifests, ``module.yaml`` in release tags) are upgraded in memory
whenever they are read. Data of a newer version is refused, never guessed at.
"""

import json
from collections.abc import Callable
from pathlib import Path

import yaml

from .files import write_durably
from .model import SCHEMA_VERSION
from .secrets import SecretsError, split_secret_values
from .state import STATE_FILE


class FormatError(ValueError):
    """The data was written in a format this Studio version cannot read."""


def _secrets_per_package(workspace: Path) -> None:
    """Format 3 keeps the values of a secret per package. Format 2 kept one value per secret id for all packages.

    Each package that Studio prepared for the target gets the value that it used until now. Thus nothing changes on
    the server, and a package that comes later gets a value of its own.
    """
    try:
        state = json.loads((workspace / STATE_FILE).read_text(encoding="utf-8"))
        split_secret_values(workspace, _declared_secrets(workspace, state.get("target") or {}))
        write_durably(workspace / STATE_FILE, json.dumps({**state, "schema": 3}).encode())
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, AttributeError, SecretsError) as exc:
        raise FormatError(f"Could not upgrade the secrets of the project: {exc}") from exc


def _declared_secrets(workspace: Path, target: dict) -> dict[str, set[str]]:
    """The secret ids of each package with a materialized release, and of each installed package.

    Studio makes the folder of a release again for each operation, thus an interrupted one can leave none. Then the
    release that the pages show or else the draft gives the ids: a value without an owner would be generated again.
    """
    manifests = [(path.parent.parent.name, path) for path in workspace.glob("releases/*/[!.]*/module.yaml")]
    for ref in filter(None, (target.get("core"), *target.get("apps", ()))):
        release = Path(ref["id"], ref["version"])
        folders = ("releases" / release, "release-observations" / release, Path("repo/packages", ref["id"]))
        found = (workspace / folder / "module.yaml" for folder in folders)
        manifests += [(ref["id"], path) for path in found if path.is_file()][:1]
    declared: dict[str, set[str]] = {}
    for package_id, path in manifests:
        specs = yaml.safe_load(path.read_text(encoding="utf-8"))["secrets"]
        declared.setdefault(package_id, set()).update(spec["id"] for spec in specs)
    return declared


def _local_backups_only(workspace: Path) -> None:
    """Format 4 has the settings of the external storage. A project of format 3 keeps all its backups on this machine.

    A missing `storage` in the state stands for these settings, thus only the number changes.
    """
    try:
        state = json.loads((workspace / STATE_FILE).read_text(encoding="utf-8"))
        write_durably(workspace / STATE_FILE, json.dumps({**state, "schema": 4}).encode())
    except (OSError, ValueError, TypeError) as exc:
        raise FormatError(f"Could not upgrade the project state: {exc}") from exc


# The schema of state.json versions everything inside a project container or exported project file.
PROJECT_FORMAT = SCHEMA_VERSION
# Step N upgrades a workspace in place from format N to N + 1, its state.json included.
PROJECT_STEPS: dict[int, Callable[[Path], None]] = {2: _secrets_per_package, 3: _local_backups_only}
# Step N upgrades a snapshot manifest (internal snapshot schema N) or a module.yaml (package schema N).
SNAPSHOT_STEPS: dict[int, Callable[[dict], dict]] = {}
PACKAGE_STEPS: dict[int, Callable[[dict], dict]] = {}


def migrate_project(workspace: Path) -> int | None:
    """Upgrade an opened workspace to PROJECT_FORMAT; the format it had, or None if nothing changed.

    Unreadable state is left to the strict state validation, which names the problem.
    """
    try:
        found = json.loads((Path(workspace) / STATE_FILE).read_text(encoding="utf-8")).get("schema")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        return None
    if not _older_or_newer(found, PROJECT_FORMAT, PROJECT_STEPS, "The project"):
        return None
    for version in range(found, PROJECT_FORMAT):
        PROJECT_STEPS[version](Path(workspace))
    return found


def upgrade_document(raw: object, current: int, steps: dict[int, Callable[[dict], dict]], name: str) -> object:
    """An immutable document in the current format; anything else is left to the format's own validation."""
    if not isinstance(raw, dict) or not _older_or_newer(found := raw.get("schema"), current, steps, name):
        return raw
    for version in range(found, current):
        raw = steps[version](raw)
    return raw


def _older_or_newer(found: object, current: int, steps: dict, name: str) -> bool:
    """True for an older format this version upgrades; raises for a newer or a dropped one."""
    if type(found) is not int or found == current:
        return False
    if found > current:
        raise FormatError(
            f"{name} comes from a newer VPSmith version (format {found}); "
            f"this version reads up to format {current}. Update Studio."
        )
    if any(version not in steps for version in range(found, current)):
        raise FormatError(f"{name} has format {found}, which this VPSmith version does not read any more.")
    return True
