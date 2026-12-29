"""The external storages of a project: connect them, choose what goes where, and get a project back from one."""

from dataclasses import replace

from flask import Blueprint, abort, redirect, render_template, request

from vpsmith.platform.checks import ModelError
from vpsmith.platform.external import (
    ExternalError,
    ExternalStore,
    StorageAccess,
    backup_password,
    delete_storage_key,
    save_storage_key,
)
from vpsmith.platform.external_backups import ExternalBackups
from vpsmith.platform.storage_settings import LOCAL, STORAGE_IDS, BackupPlan, ExternalStorage, StorageSettings

from .common import FormError, containers, form_page, persist_project, workspace
from .i18n import _
from .plans import read_plan, sign_plan
from .storage_page import removed_by, removed_exports, storage_values

bp = Blueprint("storage", __name__)
# The providers that the form names. Each S3 storage works: the name is only for the pages.
PROVIDERS = ("Backblaze B2", "Hetzner", "Cloudflare R2", "IDrive e2")
CAUSES = ("update", "manual")


@form_page("storage.plan_settings", "storage.remove_storage")
@bp.get("/storage")
def storage_page():
    return render_template("storage.html", **storage_values(workspace()))


@form_page("storage.connect_storage")
@bp.get("/storage/connect")
def connect_page():
    ws = workspace()
    settings = ws.state.storage
    storage = settings.storage(request.values.get("storage", ""))
    if storage is None and len(settings.storages) == len(STORAGE_IDS):
        abort(409, "The project already has two external storages.")
    saved_key_id = ws.storage_accesses[storage.id].key_id if storage else ""
    return render_template("storage_connect.html", storage=storage, saved_key_id=saved_key_id)


@bp.post("/storage/connect")
def connect_storage():
    """Test the access with a small file, prepare the storage for backups and only then save it."""
    ws = workspace()
    settings = ws.state.storage
    storage = submitted_storage(_storage_id(settings), "connect")
    others = tuple(item for item in settings.storages if item.id != storage.id)
    if any((item.endpoint, item.bucket) == (storage.endpoint, storage.bucket) for item in others):
        raise FormError(_("Diesen Bucket nutzt das Projekt schon als anderen Speicher."), "connect", "bucket")
    key_id, key = _submitted_key(ws.storage_accesses.get(storage.id))
    store = ExternalStore(StorageAccess(storage, ws.state.project_name, key_id, key, backup_password(ws.path)))
    try:
        store.check_access()
        store.open_repository()
        ExternalBackups(ws.path, {storage.id: store}).refresh(storage.id)  # a different bucket has a different list
    except ExternalError as exc:
        raise FormError(str(exc), "connect") from None
    save_storage_key(ws.path, storage.id, key_id, key)
    storages = tuple(sorted((*others, storage), key=lambda item: item.id))
    ws.save(replace(ws.state, storage=replace(settings, storages=storages)))
    persist_project()
    containers().share_sealed()  # a different bucket has no copy of the project file yet
    return redirect("/storage?done=storage-connected")


def _storage_id(settings: StorageSettings) -> str:
    """The id of the storage that the form changes, or a free one for a new storage."""
    used = {storage.id for storage in settings.storages}
    submitted = request.form.get("storage", "")
    free = [item for item in STORAGE_IDS if item not in used]
    if submitted not in used and not free:
        abort(409, "The project already has two external storages.")
    return submitted if submitted in used else free[0]


def _submitted_key(stored: StorageAccess | None) -> tuple[str, str]:
    """The key ID and the key. Without a new key, the stored one stays if it belongs to the same key ID."""
    key_id = request.form.get("key_id", "").strip()
    kept = stored.key if stored and stored.key_id == key_id else ""
    key = request.form.get("secret_key", "").strip() or kept
    if not key_id or not key:
        raise FormError(_("Trage die Schlüssel-ID und den Schlüssel ein."), "connect", "secret_key")
    return key_id, key


def submitted_storage(storage_id: str, form: str) -> ExternalStorage:
    """The storage from the form. The endpoint can have a scheme and a final slash, as some providers show it."""
    endpoint = request.form.get("endpoint", "").strip().lower().removeprefix("https://").rstrip("/")
    provider = request.form.get("provider", "")
    try:
        return ExternalStorage(
            storage_id,
            provider if provider in PROVIDERS else endpoint,
            endpoint,
            request.form.get("bucket", "").strip(),
        )
    except ModelError as exc:
        raise FormError(str(exc), form, "bucket" if "bucket" in str(exc) else "endpoint") from None


@bp.post("/storage/plan")
def plan_settings():
    """Show what the new settings change, before anything changes."""
    ws = workspace()
    old, new = ws.state.storage, _submitted_settings(ws.state.storage)
    backups = ws.backups(with_target=False)
    snapshots = backups.snapshots()
    return render_template(
        "storage_review.html",
        **storage_values(ws, new),
        old=old,
        removed=removed_by(new, snapshots),
        removed_exports=removed_exports(new, backups.module_backups()),
        left_here=[
            entry
            for entry in snapshots
            if entry.info and LOCAL in entry.places and not new.plan(entry.info.cause).local
        ],
        plan_token=sign_plan({"operation": "storage", "old": old.to_dict(), "new": new.to_dict()}),
    )


def _submitted_settings(old: StorageSettings) -> StorageSettings:
    ids = [storage.id for storage in old.storages]
    try:
        plans = {
            cause: BackupPlan(
                request.form.get(f"{cause}_local") == "yes",
                tuple(item for item in ids if request.form.get(f"{cause}_{item}") == "yes"),
                int(request.form.get(f"{cause}_keep", "")),
            )
            for cause in CAUSES
        }
        return replace(
            old,
            **plans,
            project_file=tuple(item for item in ids if request.form.get(f"project_{item}") == "yes"),
            keep_deleted_days=int(request.form.get("keep_deleted_days", old.keep_deleted_days)),
        )
    except ModelError as exc:
        raise FormError(str(exc), "settings") from None
    except ValueError:
        raise FormError(_("Wähle, wie viele Sicherungen bleiben."), "settings") from None


@bp.post("/storage/confirm")
def confirm_settings():
    payload = read_plan(request.form.get("plan_token", ""), {"storage"})
    ws = workspace()
    if ws.state.storage.to_dict() != payload["old"]:
        abort(409, "The storage settings changed since the review. Review them again.")
    settings = replace(
        StorageSettings.from_dict(payload["new"]), replace_local=request.form.get("old_backups") == "replace"
    )
    ws.save(replace(ws.state, storage=settings))
    persist_project()
    containers().share_sealed()  # a storage that is new for the project file gets its copy now
    return redirect("/project-backups?done=storage-saved")


@bp.post("/storage/remove")
def remove_storage():
    """Forget a storage. Its bucket stays as it is, and a new connection finds the backups again."""
    ws = workspace()
    settings, storage_id = ws.state.storage, request.form.get("storage", "")
    if settings.storage(storage_id) is None:
        abort(404, "External storage not found.")
    if request.form.get("confirmed") != "yes":
        raise FormError(_("Bestätige, dass Studio den Speicher nicht mehr nutzt."), "remove-" + storage_id, "confirmed")

    def without(plan: BackupPlan) -> BackupPlan:
        storages = tuple(item for item in plan.storages if item != storage_id)
        return replace(plan, storages=storages, local=plan.local or not storages)

    ws.save(
        replace(
            ws.state,
            storage=replace(
                settings,
                storages=tuple(item for item in settings.storages if item.id != storage_id),
                update=without(settings.update),
                manual=without(settings.manual),
                project_file=tuple(item for item in settings.project_file if item != storage_id),
            ),
        )
    )
    delete_storage_key(ws.path, storage_id)
    persist_project()
    return redirect("/storage?done=storage-removed")
