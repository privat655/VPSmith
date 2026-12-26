"""The values that the page shell (`base.html`) of each page gets: the navigation, the open project and its setup."""

from flask import current_app, g

from vpsmith.platform.containers import ContainerStore, OpenContainer
from vpsmith.platform.history import last_entry
from vpsmith.platform.workspace import Workspace

from .common import csrf_token, operation_registry, submitted_form
from .i18n import ENGLISH, language
from .texts import nav_areas, notice


def shell_context(containers: ContainerStore) -> dict:
    """The values of the shell (`context_processor`). Without an open project, the shell shows no project."""
    context = {
        "language": language(),
        "english": ENGLISH if language() == "en" else {},
        "nav_areas": nav_areas(),
        "csrf_token": g.get("project_csrf_token", csrf_token(containers.current)),
        "open_project": None,
        "operation_running": False,
        "running_operation": None,
        "last_failure": None,
        "in_setup": False,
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
    running, last = operation_registry().current(), last_entry(current.path)
    target = Workspace(current.path, current.backups).state.target
    return {
        "open_project": current,
        "last_failure": last if last and last.get("status") in {"failed", "partial"} else None,
        "operation_running": running is not None,
        "running_operation": running,
        "in_setup": target is None or not target.bootstrap_complete or target.core is None,
    }
