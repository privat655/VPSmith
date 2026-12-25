import hashlib
import hmac
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from logging import Logger
from typing import TextIO

from flask import abort, current_app, g, redirect, render_template, request

from vpsmith.platform.ansible import AnsibleError, AnsibleTarget
from vpsmith.platform.backup import BackupError
from vpsmith.platform.bootstrap import classify_failure
from vpsmith.platform.containers import ContainerError, ContainerStore, OpenContainer
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.history import HistoryEntry, append_history, open_log, read_history
from vpsmith.platform.lifecycle import LifecycleError
from vpsmith.platform.manifest import InputSpec, ModulePackage
from vpsmith.platform.operations import OperationStreamError
from vpsmith.platform.runner import RunnerError
from vpsmith.platform.tools import Cancelled, OutputError, shorten
from vpsmith.platform.workflows import Outcome, WorkflowFailure
from vpsmith.platform.workspace import Workspace

NAV_AREAS = (
    ("overview", "Übersicht", "/target"),
    ("packages", "Packages", "/packages"),
    ("activity", "Aktivitäten", "/history"),
    ("backups", "Sicherungen", "/project-backups"),
    ("settings", "Einstellungen", "/settings"),
)
OP_LABELS = {
    "apply": "Anwenden",
    "remove": "Entfernen",
    "validate": "Prüfen",
    "validate-all": "Alle prüfen",
    "logs": "Dienstprotokoll",
    "start": "Starten",
    "stop": "Stoppen",
    "restart": "Neu starten",
    "bootstrap": "Bootstrap-Check",
    "test-connection": "Verbindungstest",
    "move-connection": "Verbindung wechseln",
    "snapshot": "Sicherheitspunkt",
    "snapshot-all": "Alle sichern",
    "restore": "Restore",
    "backup": "App-Export",
    "export-secrets": "Secrets rückholen",
    "release": "Freigabe",
    "retarget": "Ziel neu setzen",
    "discard-target": "Ziel verworfen",
    "host-key-reset": "Host-Key zurücksetzen",
    "password-change": "Projekt-Passwort ändern",
    "ssh-key-rotate": "SSH-Schlüssel erneuern",
    "git-rebase": "Nachziehen",
    "git-adopt": "GitHub-Stand übernehmen",
}
STATUS_LABELS = {
    "success": "Erfolgreich",
    "partial": "Teilweise",
    "failed": "Fehlgeschlagen",
    "unsupported": "Nicht unterstützt",
    "pending": "Warten",
    "running": "Läuft",
}
# Platform errors whose message is safe and useful to show in a failed operation.
REPORTED_ERRORS = (AnsibleError, BackupError, Cancelled, GitSyncError, LifecycleError, RunnerError, OutputError)
FAILURE_TAIL = 100  # the last output lines a failed run's connection cause is read from


def op_label(name):
    return OP_LABELS.get(name, name)


def status_label(name):
    return STATUS_LABELS.get(name, name)


def containers():
    return current_app.config["VPSMITH_CONTAINERS"]


def operation_registry():
    return current_app.config["VPSMITH_OPERATION_REGISTRY"]


def csrf_token(opened) -> str:
    """Existing forms also bind ordinary actions to the project session that rendered them."""
    key = current_app.config["VPSMITH_CSRF_TOKEN"]
    return key if opened is None else hmac.new(key.encode(), opened.session_id.encode(), hashlib.sha256).hexdigest()


def workspace() -> Workspace:
    """The open project, loaded once per request; a page without one leads back to the start page."""
    if "workspace" not in g:
        current = containers().current
        if current is None:
            if request.method == "GET":
                abort(redirect("/"))
            abort(409, "Kein Projekt geöffnet.")
        # A concurrent GET must not render old workspace content with the next project's form token.
        g.project_csrf_token = csrf_token(current)
        g.workspace = Workspace(current.path, current.backups)
    return g.workspace


def persist_project() -> None:
    containers().persist()


def _format_value(value):
    if value is None:
        return "—"
    if value is True:
        return "ja"
    if value is False:
        return "nein"
    return str(value)


def input_changes(package: ModulePackage, old_values: dict, values: dict) -> list:
    """The inputs a plan changes as ``(label, old, new)``, in the order the package declares them."""
    return [
        (spec.label or spec.id, _format_value(old_values.get(spec.id)), _format_value(values.get(spec.id)))
        for spec in package.inputs
        if old_values.get(spec.id) != values.get(spec.id) and (spec.id in values or spec.id in old_values)
    ]


def project_start(opened):
    """Where a project just opened continues: its overview once it has a target, the setup before."""
    page = "/target" if workspace().state.target is not None else "/setup"
    return redirect(page + ("?done=migrated" if opened.migrated_from is not None else ""))


def connection_form(form: str) -> AnsibleTarget:
    try:
        port = int(request.form.get("ssh_port", "22"))
    except ValueError:
        raise FormError("Der SSH-Port muss eine Zahl von 1 bis 65535 sein.", form, "ssh_port") from None
    try:
        return AnsibleTarget(
            request.form.get("host", "").strip(), request.form.get("ssh_user", "vpsmith").strip(), port
        )
    except AnsibleError as exc:
        field = "ssh_user" if "Benutzer" in str(exc) else "ssh_port" if "Port" in str(exc) else "host"
        raise FormError(str(exc), form, field) from None


def form_inputs(package: ModulePackage, *, form: str) -> dict[str, object]:
    """Submitted inputs; an emptied field is None, so its default or no value replaces the saved one."""
    values = {}
    for spec in package.inputs:
        field = f"input_{spec.id}"
        raw = request.form.get(field)
        if spec.type == "boolean":
            values[spec.id] = raw in {"1", "true", "on", "yes"}
        elif raw == "":
            _require(spec, form, field)
            values[spec.id] = None
        elif raw is not None:
            values[spec.id] = _filled(spec, raw, form, field)
    return values


def _require(spec: InputSpec, form: str, field: str) -> None:
    """Reject the empty value of a `required` input without a default."""
    if spec.required and spec.default is None:
        raise FormError(f"{spec.label or spec.id} ist erforderlich.", form, field)


def _filled(spec: InputSpec, raw: str, form: str, field: str) -> object:
    """The value of an input that is not empty. A value that the input does not accept rejects the form."""
    label = spec.label or spec.id
    if spec.type == "choice" and raw not in spec.choices:
        raise FormError(f"{label}: ungültige Auswahl.", form, field)
    if spec.type != "integer":
        return raw
    try:
        return int(raw)
    except ValueError:
        raise FormError(f"{label} muss eine ganze Zahl sein.", form, field) from None


_NEXT_ACTION_VIEW = {
    "connect_source": (
        "Package-Quelle wählen",
        "Verwende lokales Git oder verbinde ein bestehendes privates GitHub-Repository.",
        "/setup",
        "Einrichtung öffnen",
        "href",
    ),
    "adopt_core_release": (
        "Core-Freigabe erstellen",
        "Übernehme ein Core-Beispiel und gib eine erste Version frei.",
        "/packages",
        "Packages öffnen",
        "href",
    ),
    "configure_target": (
        "Ziel-VPS einrichten",
        "Lege Host, SSH-Zugang und Cloud-init für den Ziel-VPS fest.",
        "/setup",
        "Einrichtung öffnen",
        "href",
    ),
    "git_unreachable": (
        "GitHub nicht erreichbar",
        "Die Package-Quelle antwortet nicht. Prüfe Netz oder PAT.",
        "/settings",
        "Einstellungen öffnen",
        "href",
    ),
    "git_diverged": (
        "Abweichung von GitHub klären",
        "Lokale Commits und GitHub weichen ab. Ziehe deine Commits nach oder übernimm den GitHub-Stand.",
        "/packages",
        "Packages öffnen",
        "href",
    ),
    "git_behind": (
        "GitHub-Änderungen holen",
        "Auf GitHub liegt ein neuer Stand. Synchronisiere ihn vor weiteren Änderungen.",
        "/packages",
        "Packages öffnen",
        "href",
    ),
    "git_ahead": (
        "Lokale Commits pushen",
        "Lokale Commits sind noch nicht auf GitHub. Pushe sie vor der nächsten Freigabe.",
        "/packages",
        "Packages öffnen",
        "href",
    ),
    "git_dirty": (
        "Lokale Änderungen speichern",
        "Die Arbeitskopie enthält noch nicht gespeicherte Änderungen.",
        "/packages",
        "Packages öffnen",
        "href",
    ),
    "bootstrap": (
        "Erstverbindung prüfen",
        "Prüfe, ob Cloud-init auf dem Ziel erfolgreich abgeschlossen ist. Core bleibt bis dahin blockiert.",
        "/target/bootstrap",
        "Verbinden & prüfen",
        "form",
    ),
    "apply_core": (
        "Core anwenden",
        "Installiere die freigegebene Core-Version {version}.",
        "/packages/{package}#naechster-schritt",
        "Core öffnen",
        "href",
    ),
    "adopt_core": (
        "Core-Bestand übernehmen",
        "Hole zuerst rückholbare Secrets vom Bestand. Danach wendest du die passende Core-Freigabe an.",
        "/packages",
        "Core wählen",
        "href",
    ),
    "rebuild_apply": (
        "Neuaufbau: {package} anwenden",
        "Wende die installierte Version {version} auf dem neuen Ziel an. Die Daten spielst du danach zurück.",
        "/packages/{package}#naechster-schritt",
        "Package öffnen",
        "href",
    ),
    "rebuild_first_app": (
        "Neuaufbau: DNS umstellen, dann {package} anwenden",
        "Der Core ist zurück. Stelle DNS jetzt auf die neue Adresse des VPS um, falls noch nicht geschehen; die "
        "Apps brauchen sie für Zertifikate und Aufrufe von außen. Wende dann die installierte Version {version} an. "
        "Die Daten spielst du danach zurück.",
        "/packages/{package}#naechster-schritt",
        "Package öffnen",
        "href",
    ),
    "rebuild_restore": (
        "Neuaufbau: Daten von {package} zurückspielen",
        "Spiele den Sicherheitspunkt vom {when} zurück. Erstellst du stattdessen einen neuen, startet {package} "
        "ohne die alten Daten.",
        "/internal-snapshots/restore/plan",
        "Restore planen",
        "form",
    ),
    "update": (
        "Update für {package}",
        "Version {version} ist freigegeben. Prüfe den Plan und aktualisiere.",
        "/packages/{package}#naechster-schritt",
        "Update prüfen",
        "href",
    ),
    "validation_failed": (
        "Prüfung fehlgeschlagen: {package}",
        "Sieh dir Ergebnis und Protokoll im Package an und prüfe erneut.",
        "/packages/{package}",
        "Package öffnen",
        "href",
    ),
    "stale_validation": (
        "Prüfung fällig",
        "Die letzte Prüfung liegt länger zurück oder fehlt.",
        "/target/validate-all",
        "Alle Packages prüfen",
        "form",
    ),
}


def next_action_view(action):
    entry = _NEXT_ACTION_VIEW.get(action.kind)
    if entry is None:
        return {}
    title, detail, target, button, mode = entry
    fields = {
        "package": action.failed_package_id or action.package_id,
        "version": action.version,
        "when": local_time(action.created_at),
    }
    return {
        "title": title.format(**fields),
        "detail": detail.format(**fields),
        "button": button,
        "form": target if mode == "form" else None,
        "href": target.format(**fields) if mode == "href" else None,
        # A rebuild's restore step opens the plan of exactly its safety point.
        "fields": {"snapshot": action.snapshot} if action.snapshot else {},
    }


def local_time(value) -> str:
    """ISO timestamps as the administrator reads them: local date and minute."""
    if not value:
        return "—"
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone().strftime("%d.%m.%Y %H:%M")


class FormError(Exception):
    """A rejected form submission: its page renders again with the message at the form and field."""

    def __init__(self, message: str, form: str, field: str | None = None):
        super().__init__(message)
        self.message, self.form, self.field = message, form, field


# Form POST endpoint -> view rendering the page that hosts the form (called with the URL arguments).
FORM_PAGES = {}
_UNFILLED_FIELDS = frozenset({"pat", "_csrf", "plan_token"})
_PASSWORD_FIELDS = ("password", "password_confirm")  # also current_, new_ and new_..._confirm


def form_page(*endpoints):
    def register(view):
        for endpoint in endpoints:
            FORM_PAGES[endpoint] = view
        return view

    return register


def submitted_form() -> dict:
    """Entered values to refill a rejected form; never passwords, PATs, tokens or secret values."""
    if request.method != "POST":
        return {}
    return {
        key: value
        for key, value in request.form.items()
        if key not in _UNFILLED_FIELDS and not key.startswith("secret_") and not key.endswith(_PASSWORD_FIELDS)
    }


def form_rejected(error: FormError):
    g.form_error = error
    view = FORM_PAGES.get(request.endpoint)
    if view is None:
        return render_template("error.html", message=error.message, code=400), 400
    return view(**(request.view_args or {})), 400


NOTICES = {
    "adopted": "Beispiel übernommen und gespeichert. Prüfe die Dateien und plane dann die Freigabe.",
    "created": "Gerüst angelegt und gespeichert. Fülle module.yaml und die Playbooks.",
    "file-created": "Datei angelegt und gespeichert.",
    "file-deleted": "Datei gelöscht; die Löschung ist gespeichert.",
    "saved": "Commit {commit} gespeichert.",
    "pushed": "Lokale Commits sind auf GitHub.",
    "released": "Version {version} freigegeben (Tag vpsmith/{package}/{version}).",
    "synced": "GitHub-Stand geholt.",
    "rebased": "Deine Commits liegen jetzt hinter dem GitHub-Stand und sind gepusht. Prüfe die Änderungen vor der "
    "nächsten Freigabe im Freigabe-Diff.",
    "github-adopted": "GitHub-Stand übernommen; die lokalen Commits sind verworfen.",
    "pat-saved": "Neue PAT geprüft und gespeichert.",
    "password-changed": "Projekt-Passwort geändert. Ältere Projektdateien öffnen weiterhin mit dem alten Passwort: "
    "Exportiere unter „Sicherungen“ eine frische Projektdatei und lösche die alten Kopien.",
    "host-key-reset": "Host-Key vergessen. Vergleiche beim nächsten Kontakt den neuen Fingerabdruck.",
    "connection": "Verbindung gespeichert.",
    "retarget": "Neues Ziel gespeichert. Setze Cloud-init und Public Key beim Anbieter ein und prüfe den Bootstrap.",
    "target-discarded": "Ziel verworfen. Wähle neu: einen Core für einen neuen Server oder einen bestehenden VPS.",
    "snapshot-deleted": "Sicherheitspunkt gelöscht.",
    "export-deleted": "App-Export gelöscht.",
    "migrated": "Das Projekt ist auf das Datenformat dieser VPSmith-Version aktualisiert. Ältere Versionen öffnen es "
    "nach dem nächsten Versiegeln nicht mehr; exportiere eine frische Projektdatei.",
}


def notice() -> str | None:
    """The success message a redirect announced with ``?done=<key>``."""
    template = NOTICES.get(request.args.get("done", ""))
    if template is None:
        return None
    fields = ("commit", "version", "package")
    return template.format(**{key: request.args.get(key, "")[:80] for key in fields})


def secret_rows(package: ModulePackage) -> list[dict]:
    specs = [spec for spec in package.secrets if spec.source == "user"]
    stored = workspace().stored_secrets(package)
    return [{"spec": spec, "required": spec.id not in stored, "stored": spec.id in stored} for spec in specs]


def start_stream(title: str, task, *, operation="operation", package: ModulePackage | None = None):
    """Run ``task(emit) -> Outcome`` as the single target operation with a file log.

    The stream writes into the open container's workspace and persists that container afterwards.
    The browser is redirected to the live view, so reloading it never starts the operation again.
    """
    store, opened, logger = containers(), containers().current, current_app.logger
    if opened is None:
        abort(409, "no project is open")
    wrapped = _StreamTask(task, operation, package, store, opened, logger)
    try:
        stream = operation_registry().start(title, wrapped, session_id=opened.session_id)
    except OperationStreamError as exc:
        abort(409, str(exc))
    return redirect(f"/operations/{stream.id}", code=303)


@dataclass(frozen=True)
class _Run:
    """An operation in its thread: its id, its start, and the number of entries in the history before it."""

    id: str
    started_at: str
    started: float  # `time.monotonic()` at the start, for `duration_seconds`
    before: int


class _Output:
    """The output of an operation. The log file gets each line. The live view and `tail` get `shorten(line)`."""

    def __init__(self, log: TextIO, emit: Callable[[str], None]):
        self.log, self.emit, self.tail = log, emit, deque(maxlen=FAILURE_TAIL)

    def __call__(self, line: str) -> None:
        self.log.write(line)
        self.log.flush()
        shown = shorten(line)
        self.tail.append(shown)
        self.emit(shown)


@dataclass(frozen=True)
class _StreamTask:
    """The task of a target operation that a request starts, and the open project that the task writes into."""

    task: Callable
    operation: str
    package: ModulePackage | None
    store: ContainerStore
    opened: OpenContainer
    logger: Logger

    @property
    def package_id(self) -> str | None:
        return self.package.id if self.package else None

    def __call__(self, emit: Callable[[str], None], stream_id: str) -> Outcome:
        """Do the task in the thread of the operation. Then seal the project, also after an error."""
        run = _Run(stream_id, datetime.now(UTC).isoformat(), time.monotonic(), len(read_history(self.opened.path)))
        try:
            with open_log(self.opened.path, stream_id) as log:
                output = _Output(log, emit)
                outcome = self._outcome(output, run)
                single = self._record(outcome, run)
                outcome = self._linked(outcome, single, run)
            if single is not None:  # the history and the result page show the log of the step, not this log
                (self.opened.path / "logs" / f"{stream_id}.log").unlink(missing_ok=True)
        finally:
            sealed = _seal(self.store, self.opened)
        return outcome if sealed else replace(outcome, warning=UNSEALED)

    def _outcome(self, output: _Output, run: _Run) -> Outcome:
        """The outcome of the task. An exception gives an outcome with the status "failed"."""
        try:
            outcome = self.task(output)
            if not isinstance(outcome, Outcome):
                outcome = Outcome(getattr(outcome, "status", "success"))
        except Exception as exc:
            outcome = self._failure(exc, output, run)
        if outcome.status == "failed" and self.operation != "bootstrap":
            # The bootstrap check gives its causes. Each other operation can stop because it cannot connect.
            outcome = replace(outcome, cause=classify_failure("".join(output.tail)))
        return outcome

    def _failure(self, exc: Exception, output: _Output, run: _Run) -> Outcome:
        """The outcome of an exception. The output gets one line: `vpsmith: ` and the text of `_failure_message`."""
        cause = exc.__cause__ if isinstance(exc, WorkflowFailure) else exc
        message = _failure_message(cause)
        if not isinstance(cause, REPORTED_ERRORS):
            self.logger.error("Target operation %s failed", run.id, exc_info=exc)
        output(f"vpsmith: {message}\n")
        progress = exc.outcome if isinstance(exc, WorkflowFailure) else Outcome("failed")
        return replace(progress, package_id=self.package_id, exit_code=_exit_code(exc), error=message)

    def _record(self, outcome: Outcome, run: _Run) -> dict | None:
        """If the operation is one step with the same name and result, give the history entry of that step.

        If not, add an entry for the operation after the entries of its steps.
        """
        steps = read_history(self.opened.path)[run.before :]
        status = "partial" if outcome.partial else outcome.status
        if [(step.get("operation"), step.get("status")) for step in steps] == [(self.operation, status)]:
            return steps[0]
        append_history(
            self.opened.path,
            HistoryEntry(
                run.id,
                self.operation,
                self.package_id or "project",
                self.package.version if self.package else "unknown",
                status,
                outcome.exit_code,
                f"logs/{run.id}.log",
                error=outcome.error,
                started_at=run.started_at,
                duration_seconds=round(time.monotonic() - run.started, 1),
            ),
        )
        return None

    def _linked(self, outcome: Outcome, single: dict | None, run: _Run) -> Outcome:
        """The outcome with the operation, the package and the log that the result page shows.

        The page shows the log of the `operation_id` from the task. If there is none, it shows the log of the
        `single` step. If there is no `single` step, it shows the log of this operation.
        """
        return replace(
            outcome,
            operation_id=outcome.operation_id or (single or {}).get("operation_id") or run.id,
            package_id=outcome.package_id or self.package_id,
            operation=self.operation,
            version=self.package.version if self.package else outcome.version,
        )


def _failure_message(exc: Exception) -> str:
    """Platform messages are safe to show; anything else is named by its kind, with details in the Studio log."""
    if isinstance(exc, REPORTED_ERRORS):
        return str(exc)
    if isinstance(exc, OSError) and exc.filename:  # for example a station tool that is not installed
        return f"Zieloperation fehlgeschlagen: {exc.strerror or type(exc).__name__}: {exc.filename}"
    return f"Zieloperation fehlgeschlagen ({type(exc).__name__}); Details stehen im Studio-Protokoll."


UNSEALED = (
    "Das Projekt ließ sich danach nicht versiegeln; der Arbeitsbereich bleibt erhalten und wird beim nächsten "
    "Speichern oder Studio-Ende erneut versiegelt."
)


def _seal(store, opened) -> bool:
    """A failed seal never turns the operation's own result into a failure."""
    try:
        store.persist(opened)
    except (ContainerError, OSError):
        return False
    return True


def _exit_code(exc: BaseException) -> int | None:
    code = None
    while exc is not None:
        code = getattr(exc, "exit_code", code)
        exc = exc.__cause__
    return code
