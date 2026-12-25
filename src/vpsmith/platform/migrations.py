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

from .model import SCHEMA_VERSION
from .state import STATE_FILE

# The schema of state.json versions everything inside a project container or exported project file.
PROJECT_FORMAT = SCHEMA_VERSION
# Step N upgrades a workspace in place from format N to N + 1, its state.json included.
PROJECT_STEPS: dict[int, Callable[[Path], None]] = {}
# Step N upgrades a snapshot manifest (internal snapshot schema N) or a module.yaml (package schema N).
SNAPSHOT_STEPS: dict[int, Callable[[dict], dict]] = {}
PACKAGE_STEPS: dict[int, Callable[[dict], dict]] = {}


class FormatError(ValueError):
    """The data was written in a format this Studio version cannot read."""


def migrate_project(workspace: Path) -> int | None:
    """Upgrade an opened workspace to PROJECT_FORMAT; the format it had, or None if nothing changed.

    Unreadable state is left to the strict state validation, which names the problem.
    """
    try:
        found = json.loads((Path(workspace) / STATE_FILE).read_text(encoding="utf-8")).get("schema")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        return None
    if not _older_or_newer(found, PROJECT_FORMAT, PROJECT_STEPS, "Das Projekt"):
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
            f"{name} stammt von einer neueren VPSmith-Version (Format {found}); "
            f"diese Version liest bis Format {current}. Aktualisiere Studio."
        )
    if any(version not in steps for version in range(found, current)):
        raise FormatError(f"{name} hat Format {found}, das diese VPSmith-Version nicht mehr liest.")
    return True
