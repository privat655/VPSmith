from flask import Blueprint, Response, abort, current_app, redirect, render_template, request

from vpsmith.platform.bootstrap import BootstrapError
from vpsmith.platform.containers import ContainerError
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.history import record_action
from vpsmith.platform.manifest import PackageError, discover_packages, working_packages
from vpsmith.platform.overview import stations
from vpsmith.platform.secrets import ensure_local_age_identity
from vpsmith.platform.workspace import GitHubAccess, WorkspaceError

from .common import (
    FormError,
    connection_form,
    containers,
    form_inputs,
    form_page,
    persist_project,
    project_start,
    workspace,
)
from .overview_page import has_released_core, latest_releases
from .target_plans import bootstrapped, known_fingerprint

bp = Blueprint("setup", __name__)


def _github_form() -> GitHubAccess:
    return GitHubAccess(
        request.form.get("username", "").strip(),
        request.form.get("repository", "").strip(),
        request.form.get("pat", ""),
    )


@bp.post("/projects/new")
def create_project():
    password = request.form.get("password", "")
    if password != request.form.get("password_confirm", ""):
        raise FormError("Die Passwörter stimmen nicht überein.", "create", "password_confirm")
    if request.form.get("password_loss") != "yes":
        raise FormError("Bestätige, dass es keinen Wiederherstellungsweg gibt.", "create", "password_loss")
    store = containers()
    try:
        current = store.create(request.form.get("name", "").strip(), password)
    except ContainerError as exc:
        raise FormError(str(exc), "create", "password" if "Passwort" in str(exc) else "name") from None
    try:
        ensure_local_age_identity(current.path)
        store.persist(current)
    except Exception:
        store.discard_current(current.name)
        raise
    return redirect("/setup")


@bp.post("/projects/open")
def open_project():
    try:
        opened = containers().open(request.form.get("name", "").strip(), request.form.get("password", ""))
    except ContainerError as exc:
        raise FormError(str(exc), "open", "password") from None
    return project_start(opened)


@bp.post("/projects/recover")
def recover_project():
    name = request.form.get("name", "").strip()
    try:
        opened = containers().recover(name, request.form.get("password", ""))
    except ContainerError as exc:
        raise FormError(str(exc), f"recover-{name}", "password") from None
    return project_start(opened)


@bp.post("/projects/discard-unsealed")
def discard_unsealed():
    name = request.form.get("name", "").strip()
    if request.form.get("confirm") != "yes":
        raise FormError(
            "Bestätige, dass die nicht versiegelten Änderungen verloren gehen.", f"recover-{name}", "confirm"
        )
    try:
        containers().discard_unsealed(name)
    except ContainerError as exc:
        raise FormError(str(exc), f"recover-{name}") from None
    return redirect("/")


@bp.post("/projects/close")
def close_project():
    containers().close()
    return redirect("/")


@form_page(
    "setup.connect_github",
    "setup.cloud_init",
    "setup.adopt_target",
    "setup.correct_connection",
    "setup.discard_target",
)
@bp.get("/setup")
def setup_page():
    ws = workspace()
    state = ws.state
    cores, core_example = (), None
    if ws.connected and state.target is None:
        cores = [_newest_release(ws, package) for package in working_packages(ws.repo) if package.kind == "core"]
        if not cores:
            core_example = next(
                (
                    package
                    for package in discover_packages(current_app.config["VPSMITH_EXAMPLES_DIR"])
                    if package.kind == "core" and not (ws.repo / "packages" / package.id).exists()
                ),
                None,
            )
    return render_template(
        "setup.html",
        state=state,
        connected=state.source is not None,
        cores=cores,
        core_example=core_example,
        cloud_init=ws.cloud_init,
        public_key=ws.public_key,
        platform=_desired_platform(ws),
    )


def _newest_release(ws, core):
    """A Core with its newest release, observed: Cloud-init comes from that release and takes its inputs.

    ``(core, None, False)`` when it has no release yet, ``(core, None, True)`` when the newest one cannot be loaded.
    """
    try:
        releases = ws.releases(core.id)
        return core, ws.observe(core.id, *releases[-1]) if releases else None, False
    except (PackageError, GitSyncError):
        return core, None, True


def _desired_platform(ws):
    target = ws.state.target
    desired = target and target.desired_core
    if desired is None:
        return None
    try:
        return ws.observe(desired.id, desired.version, desired.release_tag).platform
    except (PackageError, GitSyncError):
        return None


@bp.get("/settings")
def settings_page():
    ws = workspace()
    fingerprint = None if ws.state.target is None else known_fingerprint(ws)
    has_core = ws.connected and has_released_core(latest_releases(ws))
    return render_template(
        "settings.html", state=ws.state, fingerprint=fingerprint, stations=stations(ws.state, has_core)
    )


form_page("setup.replace_pat", "setup.change_password", "setup.reconnect_github", "target.retarget_plan")(settings_page)


@bp.post("/project/github")
def connect_github():
    try:
        workspace().connect_github(_github_form())
    except GitSyncError as exc:
        raise FormError(str(exc), "github") from None
    persist_project()
    return redirect("/setup")


@bp.post("/project/local")
def use_local_git():
    workspace().use_local_git()
    persist_project()
    return redirect("/setup")


@bp.post("/project/github/reconnect")
def reconnect_github():
    if request.form.get("confirm") != "yes":
        raise FormError("Bestätige, dass die Arbeitskopie neu geklont wird.", "reconnect", "confirm")
    ws = workspace()
    if not ws.remote:
        raise WorkspaceError("Dieses Projekt nutzt kein GitHub.")
    try:
        ws.reconnect_github(_github_form())
    except (GitSyncError, WorkspaceError) as exc:
        raise FormError(str(exc), "reconnect") from None
    persist_project()
    return redirect("/packages?done=synced")


@bp.post("/project/pat")
def replace_pat():
    try:
        workspace().replace_token(request.form.get("pat", ""))
    except GitSyncError as exc:
        raise FormError(f"Neue PAT abgelehnt: {exc}", "pat", "pat") from None
    persist_project()
    return redirect("/settings?done=pat-saved")


@bp.post("/project/password")
def change_password():
    new = request.form.get("new_password", "")
    if new != request.form.get("new_password_confirm", ""):
        raise FormError("Die neuen Passwörter stimmen nicht überein.", "password", "new_password_confirm")
    if request.form.get("old_copies") != "yes":
        raise FormError("Bestätige, dass ältere Projektdateien das alte Passwort behalten.", "password", "old_copies")
    try:
        containers().change_password(request.form.get("current_password", ""), new)
    except ContainerError as exc:
        field = "current_password" if str(exc).startswith("Das bisherige") else "new_password"
        raise FormError(str(exc), "password", field) from None
    text = "Projekt-Passwort geändert. Ältere Projektdateien öffnen weiterhin mit dem alten Passwort.\n"
    record_action(workspace().path, "password-change", text)
    persist_project()
    return redirect("/settings?done=password-changed")


@bp.post("/setup/cloud-init")
def cloud_init():
    ws = workspace()
    package_id, version = request.form.get("core_id", "").strip(), request.form.get("version", "").strip()
    form = f"cloud-init-{package_id}-{version}"
    connection = connection_form(form)
    try:
        package = ws.release(package_id, version)
        ws.configure_cloud_init(package, connection, form_inputs(package, form=form))
    except (BootstrapError, PackageError, OSError, ValueError) as exc:
        raise FormError(str(exc), form) from None
    persist_project()
    return redirect("/setup")


@bp.post("/setup/adopt-target")
def adopt_target():
    ws = workspace()
    ws.adopt_target(connection_form("adopt"))
    persist_project()
    return redirect("/setup")


@bp.post("/setup/connection")
def correct_connection():
    """Before the first bootstrap; afterwards "Ziel neu setzen" in the settings plans the change."""
    ws = workspace()
    if bootstrapped(ws):
        abort(409, "Der Bootstrap ist geprüft. Ein neues Ziel setzt du in den Einstellungen mit Plan und Bestätigung.")
    ws.retarget(connection_form("connection"))
    persist_project()
    return redirect("/setup?done=connection")


@bp.post("/setup/discard-target")
def discard_target():
    """Back to step 2 before the first bootstrap, for example after choosing the existing VPS by mistake."""
    if request.form.get("confirm") != "yes":
        raise FormError("Bestätige, dass Verbindung und Cloud-init verworfen werden.", "discard", "confirm")
    ws = workspace()
    target = ws.discard_target()
    core = target.desired_core
    discarded = f" und die Cloud-init aus {core.id} {core.version}" if core else ""
    text = f"Ziel {target.user}@{target.host}:{target.port}{discarded} vor dem ersten Bootstrap verworfen.\n"
    record_action(ws.path, "discard-target", text)
    persist_project()
    return redirect("/setup?done=target-discarded")


@bp.get("/setup/downloads")
def setup_downloads():
    ws = workspace()
    kind = request.args.get("type", "")
    if kind == "cloud-init":
        content = _generated(ws.cloud_init, "Für dieses Projekt wurde noch kein Cloud-init erzeugt.")
        return Response(
            content,
            mimetype="text/yaml",
            headers={"Content-Disposition": "attachment; filename=cloud-init.yaml"},
        )
    if kind == "public-key":
        public_key = _generated(ws.public_key, "Für dieses Projekt wurde noch kein SSH-Schlüssel erzeugt.")
        return Response(
            public_key + "\n",
            mimetype="text/plain",
            headers={"Content-Disposition": "attachment; filename=vpsmith_ed25519.pub"},
        )
    abort(400, "Unbekannter Download.")


def _generated(content: str | None, missing: str) -> str:
    """The file `content` that Studio made for the project. If there is no file yet, stop with 404 and `missing`."""
    if content is None:
        abort(404, missing)
    return content
