"""The plan of an apply or a remove of a package release, and the start of the plan after its confirmation."""

from dataclasses import dataclass, field

from flask import abort, request

from vpsmith.platform import workflows
from vpsmith.platform.gitsync import GitRepo, GitSyncError, diff_refs
from vpsmith.platform.history import read_history
from vpsmith.platform.lifecycle import ApplicationLifecycle
from vpsmith.platform.manifest import ModulePackage, PackageError, SecretSpec, resolve_inputs
from vpsmith.platform.model import PackageRef, TargetState
from vpsmith.platform.overview import Rollback, adopting, previous_version, rollback
from vpsmith.platform.runner import plan_apply_state
from vpsmith.platform.secrets import check_secret_values, ensure_secret_values
from vpsmith.platform.workspace import Workspace, WorkspaceError

from .common import (
    FormError,
    form_inputs,
    input_changes,
    op_label,
    persist_project,
    secret_rows,
    start_stream,
    workspace,
)
from .plans import hold_secrets, plan_context, sign_plan, take_held_secrets

# The apply forms of a package page: the release that the page offers, "Konfiguration ändern" and "Zurück".
# A form that the plan rejects shows its error.
APPLY_FORMS = frozenset({"apply", "configure", "back"})
# The way back of a plan (`overview.rollback`). The texts name only the ways back that Studio has after the plan.
ROLLBACK = {
    "fix_core": "Ein Core lässt sich nicht entfernen. Rückweg: eine korrigierte Core-Freigabe anwenden; die Cloud-init "
    "gilt erst beim nächsten Neuaufbau.",
    "remove_app": "Rückweg: Package entfernen, falls das Ergebnis nicht überzeugt.",
    "previous_values": "Rückweg: dieselbe Version mit den bisherigen Werten erneut anwenden.",
    "update_again": "Rückweg: wieder auf {version} aktualisieren.",
    "back": "Rückweg: auf der Package-Seite „Zurück auf {version}“.",
    "restore_snapshot": "Rückweg: der Sicherheitspunkt des aktuellen Stands wird vor dem Update erstellt und lässt sich "
    "per Replace-Restore wiederherstellen.",
    "reinstall": "Rückweg: das Package aus einer Freigabe neu installieren.",
    "reinstall_restore": "Rückweg: Version {version} neu installieren und den Sicherheitspunkt von vor dem Entfernen "
    "zurückspielen.",
}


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
        abort(404, f"Freigabe nicht verfügbar: {exc}")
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
    status: list = field(default_factory=list)  # (label, status) of each secret of the package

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
    steps: list = field(default_factory=list)  # the steps of the operation, without the safety points
    removed: tuple = ()  # the secrets that a remove deletes. Secrets that other packages use stay.
    installed_package: ModulePackage | None = None
    adopt_snapshot: bool = False  # a safety point of the data on an adopted VPS, if the form selects it
    reinstall: str | None = None  # the safety point that a reinstall starts from
    secrets: _Secrets = field(default_factory=_Secrets)

    @property
    def page_steps(self) -> list[str]:
        steps = list(self.steps)
        if self.snapshot:
            steps.insert(0, "Sicherheitspunkt (interner Snapshot) des aktuellen Stands erstellen")
        if self.adopt_snapshot:
            steps.insert(0, "Bestand als Sicherheitspunkt sichern, wenn unten gewählt")
        return steps

    @property
    def affected_paths(self) -> tuple:
        installed = self.installed_package.persistent_paths if self.installed_package else ()
        return tuple(dict.fromkeys((*installed, *self.package.persistent_paths)))

    def payload(self) -> dict:
        """The values of the signed plan. The entered secrets stay in the memory of Studio, not in the plan."""
        package, entered = self.package, self.secrets.entered
        update_snapshot = self.operation == "apply" and self.snapshot
        return {
            "operation": self.operation,
            "package_id": package.id,
            "version": package.version,
            "release_tag": package.release_tag,
            "release_commit": package.release_commit,
            "inputs": self.values,
            "context": plan_context(package, self.installed_package if update_snapshot else None, held=entered),
            "held": hold_secrets(entered),
            "save_current": self.operation == "remove" and self.snapshot,
            "reinstall": self.reinstall,
            "adopt_snapshot": self.adopt_snapshot,
        }


def plan_page(package_id: str, operation: str, version: str | None) -> dict:
    """The values of the page `plan.html` for an apply or a remove plan of a release."""
    if operation not in {"apply", "remove"}:
        abort(400, "operation does not use this plan")
    ws = workspace()
    plan = _apply_plan(ws, package_id, version) if operation == "apply" else _remove_plan(ws, package_id, version)
    package, installed = plan.package, plan.installed
    git_repo = GitRepo(ws.repo, ws.token)
    diff = diff_refs(git_repo, installed.release_tag if installed else None, package.release_tag, package.id)
    target = ws.state.target
    view = _plan_view(plan, target.desired_core if package.kind == "core" and target else None)
    payload = plan.payload()
    return {
        "package": package,
        "operation": plan.operation,
        "steps": plan.page_steps,
        "diff": diff,
        "view": view,
        "snapshot": plan.snapshot,
        "secret_status": plan.secrets.status,
        "removed_secrets": [spec.label or spec.id for spec in package.secrets if spec.id in plan.removed],
        "kept_secrets": [spec.label or spec.id for spec in package.secrets if spec.id not in plan.removed],
        "affected_paths": plan.affected_paths,
        "adopt_snapshot": plan.adopt_snapshot,
        "plan_token": sign_plan(payload),
    }


def _apply_plan(ws: Workspace, package_id: str, version: str | None) -> _Plan:
    """The plan of an apply. A reinstall gets the release and the inputs from its safety point."""
    reinstall = request.form.get("snapshot")
    package, supplied = _planned_release(ws, package_id, version, reinstall)
    form = request.form.get("form_name") if request.form.get("form_name") in APPLY_FORMS else "apply"
    adopt = not reinstall and adopting(ws.state, package.id)
    secrets = _plan_secrets(package, form, reinstall, adopt)
    if not reinstall:
        supplied = form_inputs(package, form=form)
    steps, values, removed = _planned_inputs(package, "apply", supplied)
    try:
        workflows.check_apply(ws, package)
    except WorkspaceError as exc:
        raise FormError(str(exc), form) from None
    installed, installed_package = ws.installed_ref(package.id), ws.installed_release(package.id)
    update_snapshot = workflows.needs_update_snapshot(ws, package) is not None
    # On an adopted VPS, the package can be there before the first apply. Its data can get a safety point first.
    adopt_snapshot = adopt and bool(package.persistent_paths)
    return _Plan(
        package,
        "apply",
        values,
        installed,
        update_snapshot,
        steps=steps,
        removed=removed,
        installed_package=installed_package,
        adopt_snapshot=adopt_snapshot,
        reinstall=reinstall,
        secrets=secrets,
    )


def _remove_plan(ws: Workspace, package_id: str, version: str | None) -> _Plan:
    """The plan of a remove. Its safety point keeps the data, if the current target has the app."""
    package = executable_release(package_id, version)
    steps, values, removed = _planned_inputs(package, "remove", {})
    installed, installed_package = ws.installed_ref(package.id), ws.installed_release(package.id)
    save_current = workflows.saves_before_remove(ws, package)
    return _Plan(package, "remove", values, installed, save_current, steps, removed, installed_package)


def _planned_release(ws: Workspace, package_id: str, version: str | None, reinstall: str | None) -> tuple:
    """The release of an apply plan, and the inputs of a reinstall. Without a reinstall, the form gives the inputs."""
    if not reinstall:
        return executable_release(package_id, version), None
    package, supplied = ws.backups(with_target=False).plan_reinstall(reinstall)
    if package.id != package_id:
        abort(400, "Der Sicherheitspunkt gehört zu einem anderen Package.")
    return package, supplied


def _plan_secrets(package: ModulePackage, form: str, reinstall: str | None, adopt: bool) -> _Secrets:
    """The secrets of an apply plan. A reinstall keeps the stored secrets."""
    stored = workspace().stored_secrets(package)
    entered = {} if reinstall else _entered_secrets(package, form)
    status = [
        (spec.label or spec.id, "gespeichert" if reinstall else _secret_status(spec, entered, stored, adopt))
        for spec in package.secrets
    ]
    return _Secrets(entered, stored, status)


def _entered_secrets(package: ModulePackage, form: str) -> dict:
    """The user secrets that the form enters for a plan. Only the confirmation stores them.

    If a necessary secret has no value, the form is rejected.
    """
    rows = secret_rows(package)
    supplied = {
        row["spec"].id: request.form[f"secret_{row['spec'].id}"]
        for row in rows
        if request.form.get(f"secret_{row['spec'].id}")
    }
    missing = [row["spec"] for row in rows if row["required"] and row["spec"].id not in supplied]
    if missing:
        labels = ", ".join(spec.label or spec.id for spec in missing)
        raise FormError(f"Pflicht-Secret fehlt: {labels}.", form, f"secret_{missing[0].id}")
    check_secret_values(supplied)
    return supplied


def _secret_status(spec: SecretSpec, entered: dict, stored: dict, adopt: bool) -> str:
    """The change that the plan makes to a secret, but never its value."""
    if spec.source != "user":
        if spec.id in stored:
            return "vom Package verwaltet; gespeichert"
        return "vom Package verwaltet; wird mit der Bestätigung erzeugt" + (
            ". Achtung: Der Bestand auf dem VPS nutzt vermutlich einen eigenen Wert, und ein neuer kann seine Daten "
            "unlesbar machen. Hole ihn vorher mit „Secrets vom Bestand rückholen“ zurück."
            if adopt
            else ""
        )
    if spec.id not in entered:
        return "gespeichert"
    if spec.id in stored:
        return "neu eingegeben; ersetzt mit der Bestätigung den gespeicherten Wert"
    return "neu eingegeben; wird mit der Bestätigung gespeichert"


def _planned_inputs(package: ModulePackage, operation: str, supplied: dict) -> tuple[list, dict, tuple]:
    """The steps, the inputs and the secrets that a remove deletes. Secrets that other packages use stay."""
    ws = workspace()
    if package.kind == "app":
        planned = ApplicationLifecycle(ws.path, ws.target).plan(package, operation, inputs=supplied)
        return list(planned.steps), planned.input_values, planned.delete_secrets
    if operation != "apply":
        abort(400, "Ein Core lässt sich nicht entfernen.")
    return _core_inputs(ws, package, supplied)


def _core_inputs(ws: Workspace, package: ModulePackage, supplied: dict) -> tuple[list, dict, tuple]:
    """The steps and the inputs of a Core apply.

    The previous values come from the Core on the target, or else from the Core of the Cloud-init, if it is this
    package.
    """
    target = ws.state.target
    if not _core_allowed(target):
        abort(409, "Der Core lässt sich erst nach erfolgreichem Bootstrap-Check anwenden.")
    previous = target.core or target.desired_core
    values = resolve_inputs(package, supplied, previous.input_values if previous and previous.id == package.id else {})
    plan_apply_state(ws.path, package, values)
    return ["apply", "validate"], values, ()


def _core_allowed(target: TargetState | None) -> bool:
    return target is not None and (target.core is not None or target.bootstrap_complete)


def _plan_view(plan: _Plan, desired: PackageRef | None = None) -> dict:
    """The texts of a plan page. For a Core plan, `desired` is the Core reference of the Cloud-init of the target."""
    package, installed = plan.package, plan.installed
    old = installed.version if installed else None
    way_back = rollback(package, plan.operation, old, snapshot=plan.snapshot)
    view = {"old": old, "rollback": _way_back(plan, way_back), "note": None}
    if plan.operation == "remove":
        return {**view, "label": "App entfernen", "new": None, "input_changes": []}
    changes = input_changes(package, {} if installed is None else installed.input_values, plan.values)
    if plan.reinstall:
        view["label"] = f"Version {package.version} neu installieren"
        view["note"] = (
            "Version und Eingaben stammen aus dem Sicherheitspunkt. Die Secrets bleiben erhalten. "
            "Spiele nach der Installation unter Sicherungen diesen Sicherheitspunkt zurück."
        )
    else:
        view["label"] = _apply_label(package, installed, way_back)
        view["note"] = _cloud_init_note(package, installed, desired)
    return {**view, "new": package.version, "input_changes": changes}


def _way_back(plan: _Plan, way_back: Rollback) -> str:
    """The text of the way back. A safety point of an adopted VPS and a replaced secret change the text."""
    text = ROLLBACK[way_back.kind].format(version=way_back.version)
    if plan.adopt_snapshot:
        text = (
            "Rückweg mit „Bestand vorher sichern“: dessen Sicherheitspunkt unter Sicherungen zurückspielen. Ohne: "
            + text.removeprefix("Rückweg: ")
        )
    if plan.secrets.replaced:
        text += " Ein ersetzter Secret-Wert ist danach nicht mehr in Studio gespeichert."
    return text


def _apply_label(package: ModulePackage, installed: PackageRef | None, way_back: Rollback) -> str:
    """The label of an apply plan: a first apply, a way back, an update or a change of the inputs."""
    if installed is None:
        return "Core anwenden" if package.kind == "core" else "App installieren"
    if way_back.kind == "update_again":
        return f"Zurück auf {package.version}"
    if installed.version != package.version:
        return f"Auf {package.version} aktualisieren"
    return "Änderung anwenden"


def _cloud_init_note(package: ModulePackage, installed: PackageRef | None, desired: PackageRef | None) -> str | None:
    """For the first apply of a Core: the release of the Cloud-init, if it is not the planned release."""
    if installed is not None or desired is None:
        return None
    if desired.version == package.version:
        return None
    return (
        f"Die Cloud-init dieses VPS stammt aus {desired.version}. Ändert {package.version} die "
        "Cloud-init-Vorlage, gilt das erst beim nächsten Neuaufbau."
    )


def confirm_package(ws: Workspace, payload: dict):
    """Start the apply or the remove of a plan.

    The release, the project and the secrets must be the same as in the plan.
    """
    operation = payload["operation"]
    package = _confirmed_release(ws, payload)
    if package.release_commit != payload.get("release_commit"):
        abort(409, "Die Freigabe hat sich seit dem Plan geändert. Erstelle den Plan neu.")
    snapshot = operation == "apply" and workflows.needs_update_snapshot(ws, package)
    held = take_held_secrets(payload.get("held"))
    if plan_context(package, snapshot or None, held=held) != payload.get("context"):
        abort(409, "Projektzustand oder Secrets haben sich seit dem Plan geändert. Erstelle den Plan neu.")
    task = _remove_task(ws, package, payload) if operation == "remove" else _apply_task(ws, package, payload, held)
    persist_project()
    ws.require_target()
    return start_stream(f"{op_label(operation)} {package.id}", task, operation=operation, package=package)


def _confirmed_release(ws: Workspace, payload: dict) -> ModulePackage:
    """The release of a plan. A reinstall reads its release again from its safety point."""
    if not payload.get("reinstall"):
        return executable_release(payload["package_id"], payload["version"], payload["release_tag"])
    package, inputs = ws.backups(with_target=False).plan_reinstall(payload["reinstall"])
    if package.id != payload["package_id"] or inputs != payload["inputs"]:
        abort(409, "Der Sicherheitspunkt hat sich seit dem Plan geändert. Erstelle den Plan neu.")
    return package


def _remove_task(ws: Workspace, package: ModulePackage, payload: dict):
    """The task of a remove. It makes the safety point of the data first, if the plan has it."""
    save_current = payload.get("save_current") is True
    return lambda emit: workflows.remove_app(ws, package, emit, save_current=save_current)


def _apply_task(ws: Workspace, package: ModulePackage, payload: dict, held: dict):
    """The task of an apply. The form must give the confirmation of the plan."""
    if request.form.get("confirmed") != "yes":
        abort(400, "plan confirmation is required")
    workflows.check_apply(ws, package)
    # Studio stores the entered user secrets only now. It makes the generated secrets only for an apply, too.
    ensure_secret_values(ws.path, held, (spec.id for spec in package.secrets if spec.source == "generated"))
    adopt_snapshot = payload.get("adopt_snapshot") is True and request.form.get("adopt_snapshot") == "yes"
    apply = workflows.apply_after_saving if adopt_snapshot else workflows.apply_package
    return lambda emit: apply(ws, package, payload.get("inputs", {}), emit)
