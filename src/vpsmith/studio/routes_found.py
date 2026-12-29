"""A new computer: find the copies of project files in an external storage and open a project from one."""

import secrets
import tempfile
import time
from pathlib import Path

from flask import Blueprint, abort, current_app, render_template, request

from vpsmith.platform.containers import ContainerError
from vpsmith.platform.external import ExternalError, ExternalStore, StorageAccess
from vpsmith.platform.storage_settings import STORAGE_IDS, ExternalStorage

from .common import FormError, containers, project_start, workspace
from .i18n import _, translated
from .routes_storage import submitted_storage

bp = Blueprint("found", __name__)
FOUND_LIFETIME = 900  # seconds that the access to a storage stays in memory between the search and the import


@bp.post("/projects/external")
def find_projects():
    if containers().current is not None:
        abort(409, "Close the open project first.")
    storage = submitted_storage(STORAGE_IDS[0], "find")
    key_id, key = (request.form.get(name, "").strip() for name in ("key_id", "secret_key"))
    if not key_id or not key:
        raise FormError(_("Trage die Schlüssel-ID und den Schlüssel ein."), "find", "secret_key")
    access = StorageAccess(storage, "", key_id, key)
    try:
        found = ExternalStore(access).project_files()
    except ExternalError as exc:
        raise FormError(str(exc), "find") from None
    if not found:
        raise FormError(_("In diesem Bucket liegt keine Projektdatei."), "find", "bucket")
    return _found_page(_hold(access), storage, found)


def _found_page(token: str, storage: ExternalStorage, found: dict[str, list[str]], error: str | None = None):
    page = render_template(
        "storage_found.html",
        token=token,
        storage=storage,
        found=[(project, paths[0].rsplit("/", 1)[-1][:16]) for project, paths in sorted(found.items())],
        existing={project.name for project in containers().list_projects()},
        error=translated(error),
    )
    return page, 400 if error else 200


def _hold(access: StorageAccess) -> str:
    """Keep the access in memory until the import. It never goes into the page."""
    held, now = current_app.config.setdefault("VPSMITH_FOUND_STORAGES", {}), time.time()
    for key in [key for key, (issued, _access) in held.items() if now - issued > FOUND_LIFETIME]:
        del held[key]
    token = secrets.token_urlsafe(24)
    held[token] = (now, access)
    return token


@bp.post("/projects/external/open")
def open_found_project():
    store, token = containers(), request.form.get("token", "")
    if store.current is not None:
        abort(409, "Close the open project first.")
    issued, access = current_app.config.get("VPSMITH_FOUND_STORAGES", {}).get(token, (0, None))
    if access is None or time.time() - issued > FOUND_LIFETIME:
        abort(409, "The access to the storage expired. Search for the projects again.")
    project, password = request.form.get("project", ""), request.form.get("password", "")
    found: dict[str, list[str]] = {}
    try:
        found = ExternalStore(access).project_files()
        if project not in found:
            abort(404, "The project file is not in the storage any more.")
        with tempfile.TemporaryDirectory(prefix="vpsmith-external-", dir=store.data_dir) as temporary:
            artifact = Path(temporary) / "project.vpsmith.age"
            ExternalStore(access).fetch_project_file(found[project][0], artifact)
            name = store.import_config_backup(artifact, password, replace=request.form.get("replace") == "yes")
        opened = store.open(name, password)
    except (ExternalError, ContainerError) as exc:
        return _found_page(token, access.storage, found, str(exc))
    del current_app.config["VPSMITH_FOUND_STORAGES"][token]
    external = workspace().backups(current_app.logger.warning, with_target=False).external
    if external is not None:  # the project can have disconnected its storage since then
        external.refresh_reachable()
    return project_start(opened)
