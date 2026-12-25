"""The values that the page shell (`base.html`) of each page gets: the navigation, the open project and its setup."""

from flask import current_app, g, request

from vpsmith.platform.containers import ContainerStore, OpenContainer
from vpsmith.platform.history import last_entry
from vpsmith.platform.model import State
from vpsmith.platform.workspace import Workspace

from .common import NAV_AREAS, csrf_token, notice, operation_registry, submitted_form

# The navigation areas of the pages whose paths do not start with the path of their area in `NAV_AREAS`.
AREA_ALIASES = (
    ("setup", ("/setup",)),
    (
        "settings",
        (
            "/project/github",
            "/project/local",
            "/project/pat",
            "/target/host-key",
            "/target/test",
            "/target/retarget",
        ),
    ),
    ("packages", ("/editor", "/project/release")),
    ("activity", ("/operations", "/logs")),
    ("backups", ("/internal-snapshots", "/module-backups", "/secrets/export")),
)


def shell_context(containers: ContainerStore) -> dict:
    """The values of the shell (`context_processor`). Without an open project, the shell shows no project."""
    context = {
        "nav_areas": NAV_AREAS,
        "csrf_token": g.get("project_csrf_token", csrf_token(containers.current)),
        "open_project": None,
        "active_area": None,
        "operation_running": False,
        "running_operation": None,
        "last_entry": None,
        "setup_progress": None,
        "notice": notice(),
        "studio_versions": current_app.config["VPSMITH_VERSIONS"],
        "form_error": g.get("form_error"),
        "form": submitted_form(),
    }
    current = containers.current
    if current is not None:
        context.update(_project_context(current))
    return context


def _project_context(current: OpenContainer) -> dict:
    running = operation_registry().current()
    state = Workspace(current.path, current.backups).state
    return {
        "open_project": current,
        "last_entry": last_entry(current.path),
        "active_area": _active_area(request.path),
        "operation_running": running is not None,
        "running_operation": running,
        "setup_progress": _setup_progress(state),
    }


def _active_area(path: str) -> str | None:
    alias = next((key for key, prefixes in AREA_ALIASES if path.startswith(prefixes)), None)
    return alias or next((key for key, _, prefix in NAV_AREAS if path.startswith(prefix)), None)


def _setup_progress(state: State) -> tuple[int, int] | None:
    """The number of setup steps that are done, and the number of all steps. None when all steps are done."""
    target = state.target
    steps = (
        state.source is not None,
        target is not None,
        target is not None and target.bootstrap_complete,
        target is not None and target.core is not None,
        target is not None and bool(target.apps),
    )
    return None if all(steps) else (sum(steps), len(steps))
