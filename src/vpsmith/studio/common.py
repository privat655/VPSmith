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
from vpsmith.platform.history import (
    HistoryEntry,
    append_history,
    clear_running,
    mark_running,
    open_log,
    read_history,
)
from vpsmith.platform.lifecycle import LifecycleError
from vpsmith.platform.manifest import InputSpec, ModulePackage, matches
from vpsmith.platform.operations import NOTHING_SHOWN, OperationStreamError, Shown
from vpsmith.platform.runner import RunnerError
from vpsmith.platform.tools import Cancelled, OutputError, shorten
from vpsmith.platform.workflows import Outcome, WorkflowFailure
from vpsmith.platform.workspace import Workspace

from .i18n import _, translated
from .texts import AREAS

# Platform errors whose message is safe and useful to show in a failed operation.
REPORTED_ERRORS = (AnsibleError, BackupError, Cancelled, GitSyncError, LifecycleError, RunnerError, OutputError)
FAILURE_TAIL = 100  # the last output lines a failed run's connection cause is read from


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
            abort(409, "No project is open.")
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
        return _("ja")
    if value is False:
        return _("nein")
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
        raise FormError("The SSH port must be a number from 1 to 65535.", form, "ssh_port") from None
    try:
        return AnsibleTarget(
            request.form.get("host", "").strip(), request.form.get("ssh_user", "vpsmith").strip(), port
        )
    except AnsibleError as exc:
        field = "ssh_user" if "SSH user" in str(exc) else "ssh_port" if "SSH port" in str(exc) else "host"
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
        raise FormError(_("Bitte ausfüllen: {field}", field=spec.label or spec.id), form, field)


def _filled(spec: InputSpec, raw: str, form: str, field: str) -> object:
    """The value of an input that is not empty. A value that the input does not accept rejects the form."""
    label = spec.label or spec.id
    if spec.type == "choice" and raw not in spec.choices:
        raise FormError(_("Bitte auswählen: {field}", field=label), form, field)
    if not matches(spec, raw):
        raise FormError(_("Ungültiger Wert: {field}", field=label), form, field)
    if spec.type != "integer":
        return raw
    try:
        return int(raw)
    except ValueError:
        raise FormError(_("{field} muss eine ganze Zahl sein.", field=label), form, field) from None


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
    error.message = translated(error.message)
    g.form_error = error
    view = FORM_PAGES.get(request.endpoint)
    if view is None:
        return render_template("error.html", message=error.message, code=400), 400
    return view(**(request.view_args or {})), 400


def secret_rows(package: ModulePackage) -> list[dict]:
    specs = [spec for spec in package.secrets if spec.source == "user"]
    stored = workspace().stored_secrets(package)
    return [{"spec": spec, "required": spec.id not in stored, "stored": spec.id in stored} for spec in specs]


def start_stream(operation: str, task, *, package: ModulePackage | None = None, shown: Shown = NOTHING_SHOWN):
    """Run ``task(emit) -> Outcome`` as the single target operation with a file log.

    The stream writes into the open container's workspace and persists that container afterwards.
    The browser is redirected to the live view, so reloading it never starts the operation again.
    ``shown`` has the steps of the run and the inputs of an install.
    """
    store, opened, logger = containers(), containers().current, current_app.logger
    if opened is None:
        abort(409, "no project is open")
    wrapped = _StreamTask(task, operation, package, store, opened, logger)
    try:
        shown = replace(shown, area=AREAS.get(operation, "packages"))
        if package:
            shown = replace(shown, package=package.display_name, version=package.version)
        stream = operation_registry().start(operation, wrapped, session_id=opened.session_id, shown=shown)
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
            mark_running(self.opened.path, self._entry(run))
            with open_log(self.opened.path, stream_id) as log:
                output = _Output(log, emit)
                outcome = self._outcome(output, run)
                single = self._record(outcome, run)
                outcome = self._linked(outcome, single, run)
            if single is not None:  # the history and the result page show the log of the step, not this log
                (self.opened.path / "logs" / f"{stream_id}.log").unlink(missing_ok=True)
        finally:
            clear_running(self.opened.path)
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
        duration = round(time.monotonic() - run.started, 1)
        append_history(
            self.opened.path,
            replace(
                self._entry(run),
                status=status,
                exit_code=outcome.exit_code,
                error=outcome.error,
                duration_seconds=duration,
            ),
        )
        return None

    def _entry(self, run: _Run) -> HistoryEntry:
        """The history entry of the operation while it runs."""
        version = self.package.version if self.package else "unknown"
        return HistoryEntry(
            run.id,
            self.operation,
            self.package_id or "project",
            version,
            "running",
            None,
            f"logs/{run.id}.log",
            started_at=run.started_at,
        )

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
        return f"The operation failed: {exc.strerror or type(exc).__name__}: {exc.filename}"
    return f"The operation failed ({type(exc).__name__}); the Studio log has the details."


UNSEALED = (
    "Studio could not encrypt the project afterwards. The working copy stays and Studio encrypts it at the next "
    "save or stop."
)


def _seal(store, opened) -> bool:
    """A failed seal never turns the operation's own result into a failure."""
    try:
        store.persist(opened)
        store.share_sealed()
    except (ContainerError, OSError):
        return False
    return True


def _exit_code(exc: BaseException) -> int | None:
    code = None
    while exc is not None:
        code = getattr(exc, "exit_code", code)
        exc = exc.__cause__
    return code
