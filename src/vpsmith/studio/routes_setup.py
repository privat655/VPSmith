from flask import Blueprint, Response, abort, redirect, render_template, request

from vpsmith.platform.bootstrap import BootstrapError
from vpsmith.platform.checks import is_ip_address
from vpsmith.platform.containers import ContainerError
from vpsmith.platform.gitsync import GitRepo, GitSyncError, commit_changes
from vpsmith.platform.history import read_history, record_action
from vpsmith.platform.manifest import PackageError, adopt_example, working_packages
from vpsmith.platform.overview import setup_steps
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
    secret_rows,
    workspace,
)
from .drafts import make_version
from .examples import example, examples
from .i18n import COOKIE, LANGUAGES, _
from .overview_page import bootstrap_problem, has_released_core, latest_releases
from .target_plans import bootstrapped, known_fingerprint

bp = Blueprint("setup", __name__)


def _github_form() -> GitHubAccess:
    return GitHubAccess(
        request.form.get("username", "").strip(),
        request.form.get("repository", "").strip(),
        request.form.get("pat", ""),
    )


@bp.post("/language")
def choose_language():
    """Keep the language in the browser. The project file does not have it."""
    language, page = request.form.get("language"), request.form.get("next")
    if language not in LANGUAGES:
        abort(400, "unknown language")
    response = redirect(page if page in {"/", "/settings"} else "/")
    response.set_cookie(COOKIE, language, max_age=365 * 24 * 3600, httponly=True, samesite="Strict")
    return response


@bp.post("/projects/new")
def create_project():
    password = request.form.get("password", "")
    if password != request.form.get("password_confirm", ""):
        raise FormError(_("Die Passwörter stimmen nicht überein."), "create", "password_confirm")
    if request.form.get("password_loss") != "yes":
        raise FormError(_("Bestätige, dass du das Passwort sicher aufbewahrst."), "create", "password_loss")
    store = containers()
    try:
        current = store.create(request.form.get("name", "").strip(), password)
    except ContainerError as exc:
        raise FormError(str(exc), "create", "password" if "password" in str(exc) else "name") from None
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
        raise FormError(_("Bestätige, dass die letzten Änderungen verloren gehen."), f"recover-{name}", "confirm")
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
                    for package in examples()
                    if package.kind == "core" and not (ws.repo / "packages" / package.id).exists()
                ),
                None,
            )
    latest = latest_releases(ws) if ws.connected else {}
    desired = state.target.desired_core if bootstrapped(ws) and state.target.core is None else None
    core_release = latest.get(desired.id) if desired else None  # the last step installs the newest version
    return render_template(
        "setup.html",
        state=state,
        steps=setup_steps(state, has_released_core(latest)),
        core_release=core_release,
        core_secrets=secret_rows(core_release) if core_release else [],
        connected=state.source is not None,
        problem=bootstrap_problem(state.target, read_history(ws.path)),
        cores=cores,
        core_example=core_example,
        cloud_init=ws.cloud_init,
        public_key=ws.public_key,
        platform=_desired_platform(ws),
        host_is_address=_host_is_address(state.target),
    )


def _host_is_address(target) -> bool:
    """The DNS step of the setup needs a record for a host name, but not for an address."""
    return target is not None and is_ip_address(target.host)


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
    return render_template("settings.html", state=ws.state, fingerprint=fingerprint)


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
        raise FormError(_("Bestätige, dass lokale Commits verloren gehen."), "reconnect", "confirm")
    ws = workspace()
    if not ws.remote:
        raise WorkspaceError("This project does not use GitHub.")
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
        raise FormError(str(exc), "pat", "pat") from None
    persist_project()
    return redirect("/settings?done=pat-saved")


@bp.post("/project/password")
def change_password():
    new = request.form.get("new_password", "")
    if new != request.form.get("new_password_confirm", ""):
        raise FormError(_("Die neuen Passwörter stimmen nicht überein."), "password", "new_password_confirm")
    if request.form.get("old_copies") != "yes":
        raise FormError(
            _("Bestätige, dass ältere Projektdateien das alte Passwort behalten."), "password", "old_copies"
        )
    try:
        containers().change_password(request.form.get("current_password", ""), new)
    except ContainerError as exc:
        field = "current_password" if str(exc).startswith("The current") else "new_password"
        raise FormError(str(exc), "password", field) from None
    text = "Changed the project password. Older project files still open with the old password.\n"
    record_action(workspace().path, "password-change", text)
    persist_project()
    return redirect("/settings?done=password-changed")


@bp.post("/setup/core")
def take_core():
    """Copy the Core example into the project and make its first version."""
    source = example(request.form.get("package_id", ""))
    if source is None or source.kind != "core":
        abort(400, "unknown core example")
    ws = workspace()
    package = adopt_example(source.path, ws.require_repository())
    try:
        commit_changes(GitRepo(ws.repo, ws.token), f"Adopt {package.id} example\n", push=ws.remote)
        make_version(ws, package.id)
    finally:
        persist_project()
    return redirect("/setup?done=core-ready")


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
    """Before the first connection check; afterwards a plan on the project page makes the change."""
    ws = workspace()
    if bootstrapped(ws):
        abort(409, "The connection is already checked. Set a new server on the project page.")
    ws.retarget(connection_form("connection"))
    persist_project()
    return redirect("/setup?done=connection")


@bp.post("/setup/discard-target")
def discard_target():
    """Back to the choice of the Core before the first connection check, for example after a wrong choice."""
    if request.form.get("confirm") != "yes":
        raise FormError(_("Bestätige, dass die Angaben zum Server verworfen werden."), "discard", "confirm")
    ws = workspace()
    target = ws.discard_target()
    core = target.desired_core
    discarded = f" and the cloud-init of {core.id} {core.version}" if core else ""
    text = f"Discarded the server {target.user}@{target.host}:{target.port}{discarded} before its first connection check.\n"
    record_action(ws.path, "discard-target", text)
    persist_project()
    return redirect("/setup?done=target-discarded")


@bp.get("/setup/downloads")
def setup_downloads():
    ws = workspace()
    kind = request.args.get("type", "")
    if kind == "cloud-init":
        content = _generated(ws.cloud_init, "This project has no cloud-init yet.")
        return Response(
            content,
            mimetype="text/yaml",
            headers={"Content-Disposition": "attachment; filename=cloud-init.yaml"},
        )
    if kind == "public-key":
        public_key = _generated(ws.public_key, "This project has no SSH key yet.")
        return Response(
            public_key + "\n",
            mimetype="text/plain",
            headers={"Content-Disposition": "attachment; filename=vpsmith_ed25519.pub"},
        )
    abort(400, "Unknown download.")


def _generated(content: str | None, missing: str) -> str:
    """The file `content` that Studio made for the project. If there is no file yet, stop with 404 and `missing`."""
    if content is None:
        abort(404, missing)
    return content
