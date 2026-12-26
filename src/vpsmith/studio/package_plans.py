"""The review of an install or a remove of a package, and the start of it after the confirmation.

A review of a draft makes the next version and installs it with one confirmation (operation "rollout").
"""

from dataclasses import dataclass, field

from flask import abort, request

from vpsmith.platform import workflows
from vpsmith.platform.gitsync import GitRepo, GitSyncError, diff_refs
from vpsmith.platform.history import read_history
from vpsmith.platform.lifecycle import ApplicationLifecycle
from vpsmith.platform.manifest import InputSpec, ModulePackage, PackageError, SecretSpec, matches, resolve_inputs
from vpsmith.platform.model import PackageRef, TargetState
from vpsmith.platform.operations import Shown
from vpsmith.platform.overview import Rollback, adopting, previous_version, rebuild, rollback
from vpsmith.platform.runner import plan_apply_state
from vpsmith.platform.secrets import check_secret_values, generate_missing_secrets, merge_secret_values
from vpsmith.platform.workspace import Workspace, WorkspaceError

from .common import (
    FormError,
    form_inputs,
    input_changes,
    persist_project,
    secret_rows,
    start_stream,
    workspace,
)
from .drafts import Draft, draft_package, make_version
from .i18n import _
from .plans import hold_secrets, plan_context, sign_plan, take_held_secrets
from .rail import draft_stop, rail, server_stop

# The apply forms of a package page: the release that the page offers, "Konfiguration ändern" and the way back.
# A form that the plan rejects shows its error.
APPLY_FORMS = frozenset({"apply", "configure", "back"})


def executable_release(package_id: str, version: str | None = None, tag: str | None = None) -> ModulePackage:
    """The release for a target operation. Without a version, it is the installed release.

    Studio does a check of the installed version and of the version that an update replaced against the local
    references. It does a check of each other version against its source.
    """
    ws = workspace()
    ref = ws.installed_ref(package_id)
    try:
        if _is_installed_version(ref, version):
            package = ws.installed_release(package_id)
        elif _is_replaced_version(ws, ref, version):
            package = ws.known_release(package_id, version, tag)
        else:
            package = ws.release(package_id, version, tag)
    except (PackageError, GitSyncError) as exc:
        abort(404, f"Version not available: {exc}")
    if package is None:
        abort(404, "released package not found")
    return package


def _is_installed_version(ref: PackageRef | None, version: str | None) -> bool:
    return version is None or (ref is not None and ref.version == version)


def _is_replaced_version(ws: Workspace, ref: PackageRef | None, version: str | None) -> bool:
    return ref is not None and version == previous_version(read_history(ws.path), ref.id, ref.version)


@dataclass(frozen=True)
class _Secrets:
    """The secrets of an apply plan: the entered values, the stored values and the status of each secret."""

    entered: dict = field(default_factory=dict)
    stored: dict = field(default_factory=dict)
    status: list = field(default_factory=list)  # (id, label, status) of each secret of the package
    generated: tuple = ()  # the labels of the secrets that the confirmation makes

    @property
    def changes(self) -> list:
        """The status of each entered secret."""
        return [(label, status) for secret_id, label, status in self.status if secret_id in self.entered]

    @property
    def replaced(self) -> bool:
        return bool(set(self.entered) & set(self.stored))


@dataclass(frozen=True)
class _Plan:
    """An apply or a remove of a release: its inputs, its steps and the safety points that it makes first."""

    package: ModulePackage
    operation: str  # apply or remove
    values: dict  # the inputs of the release
    installed: PackageRef | None  # the installed reference of the package
    snapshot: bool  # a safety point of the current state comes first: before an update or before a remove
    removed: tuple = ()  # the secrets that a remove deletes
    replaced: ModulePackage | None = None  # the installed release, if an update makes a safety point of it first
    adopt_snapshot: bool = False  # a safety point of the data on an adopted VPS, if the form selects it
    reinstall: str | None = None  # the safety point that a reinstall starts from
    rebuilding: bool = False  # the installed version goes on a new server
    secrets: _Secrets = field(default_factory=_Secrets)
    draft: Draft | None = None  # the plan first makes the package of this draft a version

    @property
    def steps(self) -> tuple[str, ...]:
        """The steps that the review and the live view show (`tools.step`)."""
        first = (*(("release",) if self.draft else ()), *(("backup",) if self.snapshot or self.adopt_snapshot else ()))
        return (*first, "remove") if self.operation == "remove" else (*first, "install", "check")

    def payload(self) -> dict:
        """The values of the signed plan. The entered secrets stay in the memory of Studio, not in the plan."""
        package, entered = self.package, self.secrets.entered
        return {
            **(self.draft.payload() if self.draft else {}),
            "operation": "rollout" if self.draft else self.operation,
            "package_id": package.id,
            "version": package.version,
            "release_tag": package.release_tag,
            "release_commit": package.release_commit,
            "inputs": self.values,
            "context": plan_context(package, self.replaced, held=entered),
            "held": hold_secrets(entered),
            "save_current": self.operation == "remove" and self.snapshot,
            "reinstall": self.reinstall,
            "adopt_snapshot": self.adopt_snapshot,
            "steps": self.steps,
        }


def plan_page(package_id: str, operation: str, version: str | None) -> dict:
    """The values of the page `review.html` for an install or a remove of a release."""
    if operation not in {"apply", "remove"}:
        abort(400, "operation does not use this plan")
    ws = workspace()
    if operation == "remove":
        return _review(ws, _remove_plan(ws, package_id, version))
    reinstall = request.form.get("snapshot")
    package, supplied = _planned_release(ws, package_id, version, reinstall)
    return _review(ws, _apply_plan(ws, package, reinstall=reinstall and (reinstall, supplied)))


def rollout_page(draft: Draft) -> dict:
    """The values of the page `review.html` for a draft that one confirmation makes a version and installs."""
    ws = workspace()
    return {**_review(ws, _apply_plan(ws, draft.package, draft=draft)), **_draft_values(draft)}


def version_page(draft: Draft) -> dict:
    """The values of the page `review.html` for a draft that Studio can only make a version."""
    ws, package = workspace(), draft.package
    version = _change(draft.previous, package.version), "hot"
    return {
        "package": package,
        "operation": "release",
        "view": {
            "title": _("{name} {version} anlegen", name=package.display_name, version=package.version),
            "button": _("Version {version} anlegen", version=package.version),
            "way_back": None,
            "note": _("Auf dem Server ändert sich noch nichts."),
        },
        "steps": (),
        "rail_stops": rail(
            draft_stop(draft.previous, draft.changed), version, server_stop(ws.installed_ref(package.id))
        ),
        "diff": diff_refs(GitRepo(ws.repo, ws.token), draft.previous_tag, draft.commit, package.id),
        **_draft_values(draft),
    }


def _draft_values(draft: Draft) -> dict:
    """The plan that only makes the version, and the warning about a package that runs during its safety points."""
    token = sign_plan({**draft.payload(), "operation": "release"})
    return {"release_token": token, "unstopped": _runs_during_backups(draft.package)}


def _runs_during_backups(package: ModulePackage) -> bool:
    """True if the package has data, but not the playbooks to stop and to start its services for a safety point."""
    playbooks = [(package.path / "ansible" / f"{name}.yml").is_file() for name in ("stop", "start")]
    return bool(package.persistent_paths) and not all(playbooks)


def _change(old: str | None, new: str) -> str:
    return new if old in {None, new} else f"{old} → {new}"


def _review(ws: Workspace, plan: _Plan) -> dict:
    """The values of the page `review.html` for a plan."""
    package, installed, draft = plan.package, plan.installed, plan.draft
    target = ws.state.target
    code = draft.commit if draft else package.release_tag
    # The plan of a form keeps the entered secrets for the confirmation. The page never shows them.
    return {
        "package": package,
        "operation": plan.operation,
        "steps": plan.steps,
        "rail_stops": _review_rail(plan),
        "diff": diff_refs(GitRepo(ws.repo, ws.token), installed.release_tag if installed else None, code, package.id),
        "view": _plan_view(plan, target.desired_core if package.kind == "core" and target else None),
        "values": plan.values,
        "secret_rows": secret_rows(package),
        "secret_status": plan.secrets.status,
        "secret_changes": plan.secrets.changes,
        "removed_secrets": [spec.label or spec.id for spec in package.secrets if spec.id in plan.removed],
        "kept_secrets": [spec.label or spec.id for spec in package.secrets if spec.id not in plan.removed],
        "adopt_snapshot": plan.adopt_snapshot,
        "missing_secrets": plan.secrets.generated if adopting(ws.state, package.id) else (),
        "reinstall": plan.reinstall,
        "plan_token": sign_plan(plan.payload()),
        "edit_action": f"/project/release/{package.id}/plan" if draft else f"/target/{package.id}/plan/apply",
    }


def _review_rail(plan: _Plan) -> tuple:
    """The way of the version to the target. A new configuration and a remove do not move a version."""
    new, installed = plan.package.version, plan.installed
    same_version = installed is not None and installed.version == new
    if same_version or plan.operation == "remove":
        return ()
    draft = draft_stop(plan.draft.previous, plan.draft.changed) if plan.draft else (new, "ok")
    return rail(draft, (_change(installed.version if installed else None, new), "hot"), server_stop(installed))


def _apply_plan(
    ws: Workspace, package: ModulePackage, *, reinstall: tuple[str, dict] | None = None, draft: Draft | None = None
) -> _Plan:
    """The plan of an install. A `reinstall` has the name of its safety point, and the inputs from it."""
    form = request.form.get("form_name") if request.form.get("form_name") in APPLY_FORMS else "apply"
    adopt = not reinstall and adopting(ws.state, package.id)
    installed, replaced = ws.installed_ref(package.id), workflows.needs_update_snapshot(ws, package)
    snapshot, supplied = reinstall or (None, None)
    if supplied is None:
        supplied = _supplied_inputs(package, form, _previous_inputs(ws.state.target, package.id, installed))
    secrets = _plan_secrets(package, form, snapshot)
    values, removed = _planned_inputs(package, "apply", supplied)
    try:
        workflows.check_apply(ws, package)
    except WorkspaceError as exc:
        raise FormError(str(exc), form) from None
    return _Plan(
        package,
        "apply",
        values,
        installed,
        replaced is not None,
        removed=removed,
        replaced=replaced,
        # On an adopted VPS, the package can be there before the first apply. Its data can get a safety point first.
        adopt_snapshot=adopt and bool(package.persistent_paths),
        reinstall=snapshot,
        rebuilding=installed in rebuild(ws.state, read_history(ws.path)).apply,
        secrets=secrets,
        draft=draft,
    )


def _previous_inputs(target: TargetState | None, package_id: str, installed: PackageRef | None) -> dict:
    """The saved inputs of the package: of the installed release, or of the Core of the Cloud-init."""
    if installed is not None:
        return installed.input_values
    desired = target.desired_core if target else None
    return desired.input_values if desired is not None and desired.id == package_id else {}


def _supplied_inputs(package: ModulePackage, form: str, previous: dict) -> dict:
    """The inputs of the form. A button without a form keeps the saved inputs.

    A new input that needs a value then leads to the form.
    """
    if any(key == "form_name" or key.startswith("input_") for key in request.form):
        return form_inputs(package, form=form)
    missing = next((spec for spec in _necessary(package) if spec.id not in previous), None)
    if missing is not None:
        message = _("Bitte ausfüllen: {field}", field=missing.label or missing.id)
        raise FormError(message, "apply", f"input_{missing.id}")
    return {}


def _necessary(package: ModulePackage) -> list[InputSpec]:
    """The inputs that need a value."""
    return [spec for spec in package.inputs if spec.required and spec.default is None]


def _remove_plan(ws: Workspace, package_id: str, version: str | None) -> _Plan:
    """The plan of a remove. Its safety point keeps the data, if the current target has the app."""
    package = executable_release(package_id, version)
    values, removed = _planned_inputs(package, "remove", {})
    save_current = workflows.saves_before_remove(ws, package)
    return _Plan(package, "remove", values, ws.installed_ref(package.id), save_current, removed)


def _planned_release(ws: Workspace, package_id: str, version: str | None, reinstall: str | None) -> tuple:
    """The release of an apply plan, and the inputs of a reinstall. Without a reinstall, the form gives the inputs."""
    if not reinstall:
        return executable_release(package_id, version), None
    package, supplied = ws.backups(with_target=False).plan_reinstall(reinstall)
    if package.id != package_id:
        abort(400, "The backup belongs to another package.")
    return package, supplied


def _plan_secrets(package: ModulePackage, form: str, reinstall: str | None) -> _Secrets:
    """The secrets of an apply plan. A reinstall keeps the stored secrets."""
    stored = workspace().stored_secrets(package)
    entered = {} if reinstall else _entered_secrets(package, form)
    status = [
        (spec.id, spec.label or spec.id, _("gespeichert") if reinstall else _secret_status(spec, entered, stored))
        for spec in package.secrets
    ]
    generated = tuple(spec.label or spec.id for spec in package.secrets if spec.id not in {**stored, **entered})
    return _Secrets(entered, stored, status, () if reinstall else generated)


def _entered_secrets(package: ModulePackage, form: str) -> dict:
    """The user secrets that the form enters for a plan. Only the confirmation stores them.

    If a necessary secret has no value, or an entered value does not fit, the form is rejected.
    """
    rows = secret_rows(package)
    supplied = {
        row["spec"].id: request.form[f"secret_{row['spec'].id}"]
        for row in rows
        if request.form.get(f"secret_{row['spec'].id}")
    }
    missing = [row["spec"] for row in rows if row["required"] and row["spec"].id not in supplied]
    if missing:
        raise FormError(_("Bitte ausfüllen: {field}", field=_labels(missing)), form, f"secret_{missing[0].id}")
    _check_entered([row["spec"] for row in rows if row["spec"].id in supplied], supplied, form)
    return supplied


def _check_entered(specs: list[SecretSpec], supplied: dict, form: str) -> None:
    """Reject the form for an entered value that does not fit. A stored secret without a new value stays."""
    invalid = [spec for spec in specs if not matches(spec, supplied[spec.id])]
    if invalid:
        raise FormError(_("Ungültiger Wert: {field}", field=_labels(invalid)), form, f"secret_{invalid[0].id}")
    check_secret_values(supplied)


def _labels(specs: list[SecretSpec]) -> str:
    return ", ".join(spec.label or spec.id for spec in specs)


def _secret_status(spec: SecretSpec, entered: dict, stored: dict) -> str:
    """The change that the plan makes to a secret, but never its value."""
    if spec.id in entered:
        return _("neu, ersetzt den gespeicherten Wert") if spec.id in stored else _("neu eingegeben")
    return _("gespeichert") if spec.id in stored else _("wird erzeugt")


def _planned_inputs(package: ModulePackage, operation: str, supplied: dict) -> tuple[dict, tuple]:
    """The inputs, and the secrets that a remove deletes."""
    ws = workspace()
    if package.kind == "app":
        planned = ApplicationLifecycle(ws.path, ws.target).plan(package, operation, inputs=supplied)
        return planned.input_values, planned.delete_secrets
    if operation != "apply":
        abort(400, "A Core cannot be removed.")
    return _core_inputs(ws, package, supplied), ()


def _core_inputs(ws: Workspace, package: ModulePackage, supplied: dict) -> dict:
    """The inputs of a Core apply. The saved values fill the gaps (`_previous_inputs`)."""
    target = ws.state.target
    if not _core_allowed(target):
        abort(409, "The Core can only be installed after the connection check.")
    values = resolve_inputs(package, supplied, _previous_inputs(target, package.id, ws.installed_ref(package.id)))
    plan_apply_state(ws.path, package, values)
    return values


def _core_allowed(target: TargetState | None) -> bool:
    return target is not None and (target.core is not None or target.bootstrap_complete)


def _plan_view(plan: _Plan, desired: PackageRef | None = None) -> dict:
    """The texts of a review. For a Core plan, `desired` is the Core reference of the Cloud-init of the target."""
    package, installed = plan.package, plan.installed
    old = installed.version if installed else None
    way_back = rollback(package, plan.operation, old, snapshot=plan.snapshot)
    title, button = _headings(plan, way_back)
    view = {"title": title, "button": button, "way_back": _way_back(plan, way_back), "note": None}
    if plan.operation == "remove":
        return {**view, "input_changes": []}
    if plan.reinstall:
        view["note"] = _("Die Einstellungen stammen aus der Sicherung. Ihre Daten spielst du danach zurück.")
    else:
        view["note"] = _cloud_init_note(package, installed, desired)
    old_values = {} if installed is None else installed.input_values
    return {**view, "input_changes": input_changes(package, old_values, plan.values)}


def _headings(plan: _Plan, way_back: Rollback) -> tuple[str, str]:
    """The title of a review and the label of its button."""
    name, version, installed = plan.package.display_name, plan.package.version, plan.installed
    if plan.operation == "remove":
        title = _("{name} entfernen", name=name)
        return title, title
    install = _("{version} installieren", version=version)
    if plan.rebuilding:
        return _("Neuer Server: {package} wieder installieren", package=name), install
    if installed is None:
        return _("{name} {version} installieren", name=name, version=version), install
    if way_back.kind == "update_again":
        return _("{name} zurück auf {version}", name=name, version=version), install
    if installed.version != version:
        return _("{name} auf {version} aktualisieren", name=name, version=version), install
    return _("Konfiguration von {name} ändern", name=name), _("Änderungen anwenden")


def _way_back(plan: _Plan, way_back: Rollback) -> str | None:
    """The text of the way back. It names only a way that Studio has after the plan (`overview.rollback`)."""
    if plan.rebuilding:
        return None
    if plan.adopt_snapshot:
        return _("Zurück kommst du mit der Sicherung der vorhandenen Daten.")
    if plan.secrets.replaced:
        return _("Zurück kommst du mit den bisherigen Werten. Das alte Secret ist danach nicht mehr gespeichert.")
    version = way_back.version or ""
    return {
        "fix_core": _("Ein Core lässt sich nicht entfernen. Zurück kommst du mit einer korrigierten Version."),
        "remove_app": _("Zurück kommst du, indem du die App wieder entfernst."),
        "previous_values": _("Zurück kommst du mit den bisherigen Werten."),
        "update_again": _("Danach kannst du wieder auf {version} aktualisieren.", version=version),
        "back": _("Zurück auf {version} kommst du auf der Seite des Packages.", version=version),
        "restore_snapshot": _("Zurück kommst du mit der Sicherung, die vorher entsteht."),
        "reinstall": _("Zurück kommst du, indem du die App neu installierst."),
        "reinstall_restore": _("Zurück kommst du mit Version {version} und dieser Sicherung.", version=version),
    }[way_back.kind]


def _cloud_init_note(package: ModulePackage, installed: PackageRef | None, desired: PackageRef | None) -> str | None:
    """For the first apply of a Core: the release of the Cloud-init, if it is not the planned release."""
    if installed is not None or desired is None:
        return None
    if desired.version == package.version:
        return None
    return _("Die Cloud-init dieses Servers stammt aus {version}.", version=desired.version)


def confirm_package(ws: Workspace, payload: dict):
    """Start the install or the remove of a plan. A rollout first makes the version.

    The release, the project and the secrets must be the same as in the plan.
    """
    operation = payload["operation"]
    install = operation != "remove"
    if install and request.form.get("confirmed") != "yes":
        abort(400, "plan confirmation is required")
    package = _confirmed_release(ws, payload)
    snapshot = install and workflows.needs_update_snapshot(ws, package)
    held = take_held_secrets(payload.get("held"))
    if plan_context(package, snapshot or None, held=held) != payload.get("context"):
        abort(409, "The project state or the secrets changed since the review. Review it again.")
    if install:
        workflows.check_apply(ws, package)
    if operation == "rollout":
        package = make_version(ws, package.id, version=payload["version"], commit=payload["commit"])
    task = _apply_task(ws, package, payload, held) if install else _remove_task(ws, package, payload)
    persist_project()
    ws.require_target()
    shown = Shown(_confirmed_steps(payload), inputs=payload["inputs"])
    return start_stream("apply" if install else "remove", task, package=package, shown=shown)


def _confirmed_steps(payload: dict) -> tuple[str, ...]:
    """The steps of the plan. The safety point of the data on an adopted VPS is a choice of the confirmation."""
    dropped = payload.get("adopt_snapshot") is True and request.form.get("adopt_snapshot") != "yes"
    return tuple(step for step in payload["steps"] if not (dropped and step == "backup"))


def _confirmed_release(ws: Workspace, payload: dict) -> ModulePackage:
    """The release of a plan. A reinstall reads its release again from its safety point.

    A rollout gets the draft: `make_version` refuses a draft that is not the draft of the plan.
    """
    if payload["operation"] == "rollout":
        return draft_package(payload["package_id"], payload["version"])
    if not payload.get("reinstall"):
        package = executable_release(payload["package_id"], payload["version"], payload["release_tag"])
        if package.release_commit != payload.get("release_commit"):
            abort(409, "The version changed since the review. Review it again.")
        return package
    package, inputs = ws.backups(with_target=False).plan_reinstall(payload["reinstall"])
    if package.id != payload["package_id"] or inputs != payload["inputs"]:
        abort(409, "The backup changed since the review. Review it again.")
    return package


def _remove_task(ws: Workspace, package: ModulePackage, payload: dict):
    """The task of a remove. It makes the safety point of the data first, if the plan has it."""
    save_current = payload.get("save_current") is True
    return lambda emit: workflows.remove_app(ws, package, emit, save_current=save_current)


def _apply_task(ws: Workspace, package: ModulePackage, payload: dict, held: dict):
    """The task of an install."""
    # Studio stores the entered user secrets only now. It makes the generated secrets only for an apply, too.
    merge_secret_values(ws.path, package.id, held)
    generate_missing_secrets(ws.path, package.id, (spec.id for spec in package.secrets if spec.source == "generated"))
    adopt_snapshot = payload.get("adopt_snapshot") is True and request.form.get("adopt_snapshot") == "yes"
    apply = workflows.apply_after_saving if adopt_snapshot else workflows.apply_package
    return lambda emit: apply(ws, package, payload["inputs"], emit)
