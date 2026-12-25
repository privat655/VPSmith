"""Multi-step target workflows Studio starts after a confirmed plan.

Each function owns its whole sequence (snapshot, apply, validate, state, history) and returns
one ``Outcome``; the HTTP adapter only checks plans and starts the stream.
"""

import re
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from .ansible import AnsibleTarget, PlaybookContext, known_host_fingerprints, reset_known_host, run_playbook
from .backup import BackupError, SnapshotUnhealthy, backup_required_for_update
from .bootstrap import BOOTSTRAP_HINTS, classify_bootstrap, generate_ssh_keypair, public_key_fingerprint
from .gitsync import GitSyncError
from .history import HistoryEntry, append_history, read_history, write_log
from .lifecycle import ApplicationLifecycle, LifecycleResult
from .manifest import ModulePackage, PackageError
from .model import State
from .overview import rebuild
from .runner import OperationContext, OperationResult, RunnerError, run_operation
from .workspace import Workspace, WorkspaceError

AUTOMATION = Path(__file__).resolve().parents[3] / "automation"


@dataclass(frozen=True, slots=True)
class Outcome:
    """Result of one streamed Studio operation, shared by platform workflows and the UI."""

    status: str  # success, failed, unsupported
    package_id: str | None = None
    operation_id: str | None = None
    exit_code: int | None = None
    error: str | None = None
    partial: bool = False  # applied, but validation failed
    snapshot: bool = False  # an internal snapshot was created
    started: bool = False  # the apply playbook ran, so a failure may have changed the target partly
    retry_action: str | None = None
    operation: str | None = None  # the Studio operation kind, set when the stream starts
    version: str | None = None  # the package version the operation targeted
    artifact: str | None = None  # an app export file name
    recovered: tuple[str, ...] = ()  # secret ids recovered from the target
    unavailable: tuple[str, ...] = ()  # declared secret ids that must be set again
    kept: tuple[str, ...] = ()  # stored secret ids with a different value on the target; the stored value stays
    warning: str | None = None  # an issue after the operation itself, for example a failed seal
    cause: str | None = None  # the connection failure behind a failed run (bootstrap.classify_failure)

    @classmethod
    def of(cls, result, **extra) -> "Outcome":
        """From an OperationResult (runner) or a LifecycleResult (last step counts)."""
        last = result.steps[-1] if hasattr(result, "steps") else result
        return cls(result.status, operation_id=last.operation_id, exit_code=last.exit_code, error=last.error, **extra)


class WorkflowFailure(RuntimeError):
    """An exception after known effects; the adapter reports its cause without losing those effects."""

    def __init__(self, outcome: Outcome):
        super().__init__("target workflow failed")
        self.outcome = outcome


def needs_update_snapshot(project: Workspace, package: ModulePackage) -> ModulePackage | None:
    """The installed release to snapshot before ``package`` replaces it, if any."""
    installed = project.installed_release(package.id)
    return installed if backup_required_for_update(installed, package) else None


def _unapplied(state: State, path: Path) -> dict:
    """Installed packages the current target has not applied yet; nothing runs before its bootstrap check."""
    target = state.target
    if target is None or not target.bootstrap_complete:
        raise WorkspaceError("Prüfe zuerst den Bootstrap des Ziel-VPS.")
    return {ref.id: ref for ref in rebuild(state, read_history(path)).apply}


def check_apply(project: Workspace, package: ModulePackage) -> None:
    """A set-anew target gets the Core first and every package in its installed version, then updates."""
    state = project.state
    pending, core = _unapplied(state, project.path), state.target.core
    core_pending = core is not None and core.id in pending
    if package.kind == "app" and core_pending:
        raise WorkspaceError(f"Neuaufbau: Wende zuerst den Core {core.id} an.")
    ref = pending.get(package.id)
    if ref is not None and ref.version != package.version:
        raise WorkspaceError(
            f"Neuaufbau: Wende zuerst die installierte Version {ref.version} von {package.id} an und spiele "
            "ihre Daten zurück; aktualisiere danach."
        )


def check_snapshot(project: Workspace, package_id: str) -> None:
    """A safety point needs the package running on the current target, never an empty rebuilt one."""
    if package_id in _unapplied(project.state, project.path):
        raise WorkspaceError(f"Neuaufbau: {package_id} läuft auf diesem Ziel noch nicht. Wende es zuerst an.")


def snapshot_all(project: Workspace, emit) -> Outcome:
    """A safety point of every installed package with persistent paths; a failure does not stop the others.

    A package that does not run again afterwards keeps its safety point and makes the result partial.
    """
    failed, unhealthy = [], []
    for ref in project.installed:
        try:
            package = project.installed_release(ref.id)
            if not package.persistent_paths:
                continue
            emit(f"vpsmith: Sicherheitspunkt für {package.id} {package.version}\n")
            check_snapshot(project, package.id)
            project.backups(emit).create(package)
        except SnapshotUnhealthy as exc:
            emit(f"vpsmith: {exc}\n")
            unhealthy.append(ref.id)
        except (BackupError, GitSyncError, PackageError, RunnerError, WorkspaceError) as exc:
            emit(f"vpsmith: {ref.id}: {exc}\n")
            failed.append(ref.id)
    problems = [f"Sicherheitspunkt fehlgeschlagen: {', '.join(failed)}"] if failed else []
    if unhealthy:
        problems.append(f"gesichert, aber Neustart oder Prüfung fehlgeschlagen: {', '.join(unhealthy)}")
    return Outcome(
        "failed" if problems else "success",
        error="; ".join(problems) or None,
        partial=bool(unhealthy) and not failed,
        snapshot=True,
        retry_action="/internal-snapshots" if failed else None,
    )


def apply_package(project: Workspace, package: ModulePackage, inputs: dict, emit) -> Outcome:
    """Make the safety point before an update if necessary. Then apply and validate a Core or an app."""
    apply = _Apply(project, package, inputs, emit)
    return apply.run(snapshot=apply.update_snapshot())


def apply_after_saving(project: Workspace, package: ModulePackage, inputs: dict, emit) -> Outcome:
    """Like `apply_package`, but first save the data that an adopted VPS has for the package.

    As before an update, a problem with the restart or the check after the safety point is only a note. The apply is
    the repair.
    """
    apply = _Apply(project, package, inputs, emit)
    if not apply.update_snapshot():
        apply.adopt_snapshot()
    return apply.run(snapshot=True)


@dataclass(frozen=True, slots=True)
class _Apply:
    """The apply of a release with its inputs in a project. `emit` gets the output."""

    project: Workspace
    package: ModulePackage
    inputs: dict
    emit: Callable

    def update_snapshot(self) -> bool:
        """Make the safety point before an update if necessary. Give `True` if there is a new safety point."""
        installed = needs_update_snapshot(self.project, self.package)
        if installed is None:
            return False
        try:
            self.project.backups(self.emit).create(installed, cause="update")
        except (BackupError, RunnerError) as exc:
            raise BackupError(f"Pflicht-Sicherheitspunkt fehlgeschlagen, das Update lief nicht: {exc}") from exc
        return True

    def adopt_snapshot(self) -> None:
        """Make a safety point of the data that the VPS has for the package."""
        try:
            self.project.backups(self.emit).create(self.package, inputs=self.inputs, cause="update")
        except (BackupError, RunnerError) as exc:
            raise BackupError(
                f"Der Bestand ließ sich nicht sichern, nichts wurde angewendet: {exc}. Fehlen die Pfade, weil "
                f"{self.package.id} auf dem VPS noch nicht läuft, plane ohne „Bestand vorher sichern“."
            ) from exc

    def run(self, *, snapshot: bool) -> Outcome:
        """Apply and validate. The outcome is partial if the apply is a success and the validation is not.

        After an exception, raise `WorkflowFailure` with the effects that are known.
        """
        before = len(read_history(self.project.path))
        try:
            result, partial = self._apply_app() if self.package.kind == "app" else self._apply_core()
            return Outcome.of(result, package_id=self.package.id, partial=partial, snapshot=snapshot, started=True)
        except Exception as exc:
            partial = self._applied_since(before)
            raise WorkflowFailure(Outcome("failed", partial=partial, snapshot=snapshot, started=True)) from exc

    def _apply_app(self) -> tuple[LifecycleResult, bool]:
        lifecycle = ApplicationLifecycle(self.project.path, self.project.target, output_callback=self.emit)
        result = lifecycle.run(self.package, "apply", inputs=self.inputs)
        return result, result.status != "success" and any(step.status == "success" for step in result.steps)

    def _apply_core(self) -> tuple[OperationResult, bool]:
        context = OperationContext(self.project.path, self.project.target, output_callback=self.emit)
        applied = run_operation(context, self.package, "apply", self.inputs)
        if applied.status != "success":
            return applied, False
        validated = run_operation(context, self.package, "validate", self.inputs)
        return validated, validated.status != "success"

    def _applied_since(self, before: int) -> bool:
        """True if the history has an apply of the package that is a success after its first `before` entries."""
        applied = ("apply", "success", self.package.id)
        entries = read_history(self.project.path)[before:]
        return any(
            (entry.get("operation"), entry.get("status"), entry.get("package_id")) == applied for entry in entries
        )


def saves_before_remove(project: Workspace, package: ModulePackage) -> bool:
    """A remove keeps the package's data as a safety point first, unless the current target has none of it yet."""
    unapplied = {ref.id for ref in rebuild(project.state, read_history(project.path)).apply}
    return bool(package.persistent_paths) and package.id not in unapplied


def remove_app(project: Workspace, package: ModulePackage, emit, *, save_current: bool = False) -> Outcome:
    """Remove an app; with ``save_current`` its data becomes a safety point first, within the same stop."""
    if save_current:
        project.backups(emit).preserve(package)
    try:
        result = ApplicationLifecycle(project.path, project.target, output_callback=emit).run(
            package, "remove", destructive_confirmed=True
        )
    except Exception as exc:
        raise WorkflowFailure(Outcome("failed", snapshot=save_current)) from exc
    return Outcome.of(result, package_id=package.id, snapshot=save_current)


def direct_operation(project: Workspace, package: ModulePackage, operation: str, emit) -> Outcome:
    """validate, logs, start, stop or restart an installed package with its saved inputs."""
    if package.kind == "app" and operation != "logs":
        result = ApplicationLifecycle(project.path, project.target, output_callback=emit).run(package, operation)
    else:
        ref = project.installed_ref(package.id)
        context = OperationContext(project.path, project.target, output_callback=emit)
        result = run_operation(context, package, operation, ref.input_values)
    return Outcome.of(result, package_id=package.id, retry_action=f"/target/{package.id}/{operation}")


def validate_all(project: Workspace, packages: list[ModulePackage], emit, *, unavailable=()) -> Outcome:
    """Validate the installed packages; one whose release cannot be loaded fails without stopping the others."""
    for package_id in unavailable:
        emit(f"vpsmith: {package_id}: Freigabe nicht verfügbar, nicht prüfbar\n")
    failed = [
        *unavailable,
        *(
            package.id
            for package in packages
            if direct_operation(project, package, "validate", emit).status != "success"
        ),
    ]
    return Outcome(
        "failed" if failed else "success",
        error=f"Prüfung fehlgeschlagen: {', '.join(failed)}" if failed else None,
        retry_action="/target/validate-all",
    )


def check_bootstrap(project: Workspace, emit) -> Outcome:
    """Gate the first Core apply on a clean cloud-init result; record a diagnosis otherwise."""
    started_at, started = datetime.now(UTC).isoformat(), time.monotonic()
    completed = run_playbook(PlaybookContext(project.path, project.target, emit), AUTOMATION / "bootstrap.yml")
    succeeded = completed.returncode == 0
    error = None if succeeded else BOOTSTRAP_HINTS[classify_bootstrap(completed.stdout or "")]
    operation_id = uuid.uuid4().hex
    log = write_log(project.path, operation_id, completed.stdout or "")
    package_id, version = _bootstrap_package(project.state)
    append_history(
        project.path,
        HistoryEntry(
            operation_id,
            "bootstrap",
            package_id,
            version,
            "success" if succeeded else "failed",
            completed.returncode,
            f"logs/{log.name}",
            error=error,
            started_at=started_at,
            duration_seconds=round(time.monotonic() - started, 1),
        ),
    )
    if succeeded:
        state = project.reload()
        project.save(replace(state, target=replace(state.target, bootstrap_complete=True)))
    return Outcome(
        "success" if succeeded else "failed",
        operation_id=operation_id,
        exit_code=completed.returncode,
        error=error,
        retry_action=None if succeeded else "/target/bootstrap",
    )


def _bootstrap_package(state: State) -> tuple[str, str]:
    """The id and the version of the desired Core for the history entry of a bootstrap check."""
    desired = state.target.desired_core
    return ("core", "unknown") if desired is None else (desired.id, desired.version)


def move_connection(project: Workspace, connection: AnsibleTarget, emit) -> Outcome:
    """The same server under a new address, port or user, saved only once it shows a host key known for it.

    The ping lets OpenSSH accept the key offered at the new connection; no secrets travel. A key this project
    does not know for the server means another server: Studio forgets that key again and keeps the connection.
    """
    previous = project.target
    known = set(known_host_fingerprints(project.path, previous))
    if not known:
        raise WorkspaceError(
            "Für die bisherige Verbindung ist kein Host-Key bekannt, also lässt sich nicht prüfen, ob es derselbe "
            "Server ist. Führe zuerst den Verbindungstest aus oder setze das Ziel als neuen Server."
        )
    completed = run_playbook(PlaybookContext(project.path, connection, emit), AUTOMATION / "test-connection.yml")
    if completed.returncode != 0:
        return Outcome(
            "failed",
            exit_code=completed.returncode,
            error="Die neue Verbindung schlägt fehl; Studio behält die bisherige.",
        )
    offered = set(known_host_fingerprints(project.path, connection))
    if not offered or not offered <= known:
        if (connection.host, connection.port) != (previous.host, previous.port):
            reset_known_host(project.path, connection)
        return Outcome(
            "failed",
            error="Unter der neuen Verbindung antwortet ein Server mit anderem Host-Key. Studio behält die bisherige "
            "Verbindung; ist es ein neuer Server, setze das Ziel als neuen Server.",
        )
    project.retarget(connection, same_server=True)
    emit(f"vpsmith: derselbe Host-Key ({', '.join(sorted(offered))}); die neue Verbindung ist gespeichert.\n")
    return Outcome("success")


def rotate_ssh_key(project: Workspace, emit, seal) -> Outcome:
    """Authorize a new SSH key with the old one, connect with it, switch the project and ``seal``, revoke the old one.

    The order never locks Studio out: the project switches only once the new key connected, and it revokes the old
    key last; a failure there leaves both authorized.
    """
    old_key = (project.path / "ssh" / "id_ed25519.pub").read_text(encoding="utf-8").strip()

    def authorized(key, state, private_key=None):
        values = {
            "vpsmith_public_key": key,
            "vpsmith_key_state": state,
            # Every line of this key, whatever options or comment it carries.
            "vpsmith_key_pattern": r"(^|\s)" + re.escape(key.split()[1]) + r"(\s|$)",
        }
        completed = run_playbook(
            PlaybookContext(project.path, project.target, emit, private_key), AUTOMATION / "authorized-key.yml", values
        )
        return completed.returncode

    with tempfile.TemporaryDirectory(prefix="vpsmith-ssh-", dir=project.path) as scratch:
        private_key, public_key = generate_ssh_keypair(Path(scratch))
        new_key = public_key.read_text(encoding="utf-8").strip()
        emit(f"vpsmith: neuer Schlüssel {public_key_fingerprint(new_key)}, bisher {public_key_fingerprint(old_key)}\n")
        code = authorized(new_key, "present")
        if code:
            return Outcome(
                "failed",
                exit_code=code,
                error="Der neue Schlüssel ließ sich nicht eintragen; Studio nutzt weiter den bisherigen.",
            )
        tested = run_playbook(
            PlaybookContext(project.path, project.target, emit, private_key), AUTOMATION / "test-connection.yml"
        )
        if tested.returncode:
            authorized(new_key, "absent")
            return Outcome(
                "failed",
                exit_code=tested.returncode,
                error="Mit dem neuen Schlüssel kam keine Verbindung zustande; Studio nutzt weiter den bisherigen und hat "
                "den neuen wieder ausgetragen.",
            )
        project.replace_ssh_key(private_key, public_key)
    seal()
    emit("vpsmith: Studio nutzt jetzt den neuen Schlüssel.\n")
    code = authorized(old_key, "absent")
    if code:
        return Outcome(
            "failed",
            exit_code=code,
            partial=True,
            error=f"Der neue Schlüssel ist aktiv, der bisherige aber noch auf dem VPS eingetragen. Entferne die Zeile mit "
            f"diesem Schlüssel aus ~/.ssh/authorized_keys von {project.target.user}: {old_key}",
        )
    return Outcome("success")


def test_connection(project: Workspace, emit) -> Outcome:
    completed = run_playbook(PlaybookContext(project.path, project.target, emit), AUTOMATION / "test-connection.yml")
    succeeded = completed.returncode == 0
    return Outcome(
        "success" if succeeded else "failed",
        exit_code=completed.returncode,
        retry_action=None if succeeded else "/target/test",
    )
