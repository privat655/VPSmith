import os
import tempfile
from datetime import date
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, redirect, render_template, request, send_file

from vpsmith.platform import workflows
from vpsmith.platform.backup import BackupError, RestoredUnhealthy, SnapshotUnhealthy
from vpsmith.platform.containers import ContainerError
from vpsmith.platform.gitsync import GitRepo, GitSyncError, diff_refs
from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.operations import Shown
from vpsmith.platform.overview import rebuild
from vpsmith.platform.tools import chunks
from vpsmith.platform.workflows import Outcome

from .common import (
    FormError,
    containers,
    input_changes,
    persist_project,
    project_start,
    start_stream,
    workspace,
)
from .i18n import _, translated
from .overview_page import snapshot_groups
from .package_plans import executable_release
from .plans import plan_context, read_plan, sign_plan
from .storage_page import place_names, storage_values

bp = Blueprint("backup", __name__)
RESTORE_STEPS = ("backup", "restore", "install", "check")  # the first one only if data is there (`tools.step`)


def _installed_release(package_id: str):
    try:
        package = workspace().installed_release(package_id)
    except (PackageError, GitSyncError) as exc:
        abort(404, f"Version not available: {exc}")
    if package is None:
        abort(404, "installed package release not found")
    return package


def _module_groups():
    ws = workspace()
    groups = ws.backups(with_target=False).module_backups()
    contents = {}
    for package_id in groups:
        ref = ws.installed_ref(package_id)
        try:
            package = ref and ws.observe(ref.id, ref.version, ref.release_tag)
        except (PackageError, GitSyncError):
            package = None
        contents[package_id] = package.backup_artifact_paths if package else ()
    return [(package_id, artifacts, contents[package_id]) for package_id, artifacts in groups.items()]


@bp.get("/project-backups")
def backup_page():
    ws, store = workspace(), containers()
    backups = ws.backups(with_target=False)
    snapshots = backups.snapshots()
    return render_template(
        "backups.html",
        **storage_values(ws),
        deleted=backups.deleted_snapshots(),
        groups=snapshot_groups(ws, [entry for entry in snapshots if entry.info]),
        unreadable=[entry for entry in snapshots if not entry.info],
        module_groups=_module_groups(),
        last_export=ws.last_b2_export,
        projects_dir=store.projects_dir,
        backups_dir=store.current.backups,
    )


@bp.post("/project-backups/export")
def export_project_backup():
    store, ws = containers(), workspace()
    previous = ws.last_b2_export
    # Recorded before packing, so the exported container already carries its own export time.
    ws.record_b2_export()
    try:
        exported = store.export_config_backup()
    except Exception:
        # A blocked export must not silence the project-file reminder.
        ws.restore_b2_export(previous)
        raise
    opened, delivered = store.current, []

    def transfer():
        yield from iter(lambda: exported.read(1024 * 1024), b"")
        delivered.append(True)

    def finished():
        # Only a download handed out completely counts: an aborted one keeps the project-file reminder.
        exported.close()
        if not delivered:
            with store.request_lock():
                if store.current == opened:
                    ws.restore_b2_export(previous)

    response = Response(
        transfer(),
        mimetype="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename={opened.name}-{date.today().isoformat()}.vpsmith.age",
            "Content-Length": str(os.fstat(exported.fileno()).st_size),
        },
    )
    response.call_on_close(finished)
    return response


@bp.post("/project-backups/import")
def import_project_backup():
    store = containers()
    if store.current is not None:
        abort(409, "Close the open project first.")
    upload = request.files.get("artifact")
    if upload is None or not upload.filename:
        raise FormError(_("Wähle eine Projektdatei."), "import", "artifact")
    password = request.form.get("password", "")
    data_dir = Path(current_app.config["VPSMITH_DATA_DIR"])
    with tempfile.TemporaryDirectory(prefix="vpsmith-b2-upload-", dir=data_dir) as temporary:
        artifact = Path(temporary) / "project.vpsmith.age"
        upload.save(artifact)
        try:
            name = store.import_config_backup(artifact, password, replace=request.form.get("replace") == "yes")
        except ContainerError as exc:
            message, field = str(exc), "password" if "password" in str(exc) else "artifact"
            if "already exists" in message:
                field = "replace"
            raise FormError(message, "import", field) from None
    # The imported copy opens with the same password: one step from the chosen file to working on it.
    try:
        opened = store.open(name, password)
    except ContainerError as exc:
        message = _("Die Projektdatei ist importiert, ließ sich aber nicht öffnen: {error}", error=translated(str(exc)))
        raise FormError(message, "import") from None
    return project_start(opened)


@bp.post("/internal-snapshots")
def create_all_snapshots():
    ws = workspace()
    ws.require_target()
    return start_stream("snapshot-all", lambda emit: workflows.snapshot_all(ws, emit))


@bp.post("/internal-snapshots/<package_id>")
def create_internal_snapshot(package_id: str):
    ws, package = workspace(), _installed_release(package_id)
    ws.require_target()
    workflows.check_snapshot(ws, package.id)

    def task(emit):
        try:
            ws.backups(emit).create(package)
        except SnapshotUnhealthy as exc:
            emit(f"vpsmith: {exc}\n")
            return Outcome("failed", package_id=package.id, error=str(exc), partial=True, snapshot=True)
        return Outcome("success", package_id=package.id, snapshot=True)

    return start_stream("snapshot", task, package=package)


@bp.post("/project-backups/delete-snapshot")
def delete_snapshot():
    artifact = _snapshot(request.form.get("snapshot", ""))
    if request.form.get("confirmed") != "yes":
        abort(400, "Confirm that the backup is deleted.")
    workspace().backups(with_target=False).delete_snapshot(artifact.name)
    persist_project()
    return redirect("/project-backups?done=snapshot-deleted")


@bp.post("/project-backups/undelete-snapshot")
def undelete_snapshot():
    try:
        workspace().backups(with_target=False).undelete_snapshot(request.form.get("snapshot", ""))
    except BackupError:
        abort(404, "internal snapshot not found")
    persist_project()
    return redirect("/project-backups?done=snapshot-undeleted")


@bp.post("/project-backups/delete-export")
def delete_module_backup():
    if request.form.get("confirmed") != "yes":
        abort(400, "Confirm that the app export is deleted.")
    try:
        workspace().backups(with_target=False).delete_module_backup(
            request.form.get("package_id", ""), request.form.get("name", "")
        )
    except BackupError:
        abort(404, "App export not found.")
    persist_project()
    return redirect("/project-backups?done=export-deleted")


def _snapshot(name: str) -> Path:
    if not name or Path(name).name != name:
        abort(400, "invalid internal snapshot selection")
    try:
        return workspace().backups(with_target=False).snapshot(name)
    except BackupError:
        abort(404, "internal snapshot not found")


@bp.post("/internal-snapshots/restore/plan")
def internal_restore_plan():
    ws = workspace()
    artifact = _snapshot(request.form.get("snapshot", ""))
    backups = ws.backups(with_target=False)
    planned, blocked = None, None
    try:
        planned = backups.plan_restore(artifact)
        info = planned.info
    except (BackupError, PackageError, GitSyncError) as exc:
        info, blocked = backups.snapshot_info(artifact), str(exc)
    # The restore saves the data it replaces first, except on a rebuilt target that lacks this package's data.
    save_current = bool(planned and planned.current.persistent_paths) and not _rebuilding(backups, info.package_id)
    plan_token = planned and sign_plan(
        {
            "operation": "restore",
            "package_id": info.package_id,
            "snapshot": artifact.name,
            "version": info.package_version,
            "release_tag": info.release_tag,
            "scope": planned.scope,
            "save_current": save_current,
            "context": plan_context(planned.package, planned.current),
            "sha256": backups.fingerprint(artifact),
        }
    )
    other_release = bool(planned) and planned.package.release_tag != planned.current.release_tag
    changes = []
    if planned:
        # What else the restore sets besides the data: the snapshot's inputs, and its release's code if it differs.
        changes = input_changes(planned.package, ws.installed_ref(info.package_id).input_values, planned.inputs)
    diff = _release_diff(planned) if other_release else None
    return render_template(
        "restore_plan.html",
        info=info,
        name=planned.package.display_name if planned else info.package_id,
        blocked=blocked,
        steps=RESTORE_STEPS[0 if save_current else 1 :],
        affected_paths=planned.replace_paths if planned else info.persistent_paths,
        save_current=save_current,
        input_changes=changes,
        diff=diff,
        other_release=other_release,
        plan_token=plan_token,
        place=None if artifact.is_file() else place_names(ws.state.storage)[backups.places(artifact.name)[0]],
    )


def _rebuilding(backups, package_id: str) -> bool:
    """True if the target is new and the rebuild must restore the data of the package (`rebuild`)."""
    ws = workspace()
    restore = rebuild(ws.state, read_history(ws.path), backups.snapshots()).restore
    return package_id in {entry.info.package_id for entry in restore}


def _release_diff(planned):
    """The diff of the package code from the installed release to the release of the safety point, or None."""
    ws = workspace()
    try:
        git_repo = GitRepo(ws.repo, ws.token)
        return diff_refs(git_repo, planned.current.release_tag, planned.package.release_tag, planned.info.package_id)
    except GitSyncError:
        return None


@bp.post("/internal-snapshots/restore/confirm")
def internal_restore_confirm():
    payload = read_plan(request.form.get("plan_token", ""), {"restore"})
    if request.form.get("confirmed") != "yes":
        abort(400, "internal restore confirmation is required")
    ws = workspace()
    artifact = _snapshot(payload.get("snapshot", ""))
    if ws.backups(with_target=False).fingerprint(artifact) != payload.get("sha256"):
        abort(409, "internal snapshot changed since the restore plan")
    package = ws.known_release(payload["package_id"], payload["version"], payload["release_tag"])
    if plan_context(package, _installed_release(package.id)) != payload.get("context"):
        abort(409, "project state or package secrets changed since the restore plan")
    ws.require_target()
    save_current = payload.get("save_current") is True

    def task(emit):
        backups = ws.backups(emit)
        scope = payload["scope"]
        try:
            backups.restore(artifact, expected_package_id=package.id, expected_scope=scope, save_current=save_current)
        except RestoredUnhealthy as exc:  # the data is back: a further restore does not help, a new check can
            backups.mark_restored(artifact)
            emit(f"vpsmith: {exc}\n")
            return Outcome("failed", package_id=package.id, error=str(exc), partial=True, snapshot=save_current)
        backups.mark_restored(artifact)
        return Outcome("success", package_id=package.id, snapshot=save_current)

    return start_stream("restore", task, package=package, shown=Shown(RESTORE_STEPS[0 if save_current else 1 :]))


@bp.post("/module-backups/<package_id>")
def create_module_backup(package_id: str):
    ws, package = workspace(), _installed_release(package_id)
    ws.require_target()

    def task(emit):
        name = ws.backups(emit).create_module_backup(package)
        emit(f"vpsmith: app export saved: {name}\n")
        return Outcome("success", package_id=package.id, artifact=name)

    return start_stream("backup", task, package=package)


@bp.post("/secrets/export/<package_id>")
def export_package_secrets(package_id: str):
    """Recover the secrets of a package from the target. Only a confirmed `replace` changes a stored secret."""
    replace = request.form.get("replace") == "yes"
    if replace and request.form.get("confirmed") != "yes":
        abort(400, "Confirm that the values from the server replace the saved secrets.")
    ws, package = workspace(), executable_release(package_id, request.form.get("version") or None)
    ws.require_target()

    def task(emit):
        result = ws.backups(emit).export_secrets(package, replace=replace)
        emit("vpsmith: recovered: " + (", ".join(result.recovered) or "none") + "\n")
        emit("vpsmith: to be set again: " + (", ".join(result.unavailable) or "none") + "\n")
        emit("vpsmith: different, the saved value stays: " + (", ".join(result.kept) or "none") + "\n")
        return Outcome(
            "success",
            package_id=package.id,
            recovered=result.recovered,
            unavailable=result.unavailable,
            kept=result.kept,
        )

    return start_stream("export-secrets", task, package=package)


@bp.get("/module-backups/<package_id>/<name>")
def download_module_backup(package_id: str, name: str):
    """App exports are encrypted at rest; the download is the package's plaintext archive."""
    backups = workspace().backups(with_target=False)
    external = backups.external_export(package_id, name)
    if external is not None:
        headers = {"Content-Disposition": f"attachment; filename={name}"}
        return Response(chunks(*external), mimetype="application/x-tar", headers=headers)
    try:
        archive = backups.open_module_backup(package_id, name)
    except BackupError:
        abort(404)
    return send_file(archive, as_attachment=True, download_name=name.removesuffix(".age"), mimetype="application/zstd")
