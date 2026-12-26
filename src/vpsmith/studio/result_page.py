"""The result of a target operation: the result page and the last message of the live view."""

import json
import re
from dataclasses import dataclass

from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.model import PackageRef, TargetState
from vpsmith.platform.operations import OperationStreamError, Shown, StreamingOperation
from vpsmith.platform.workspace import Workspace, WorkspaceError

from .common import operation_registry, workspace
from .i18n import _, translated
from .overview_page import app_url
from .texts import FAILED, PARTIAL, SUCCEEDED, operation_title, step_label

LOG_TAIL_LINES = 200
ERROR_TAIL_LINES = 20
FAILED_TASK = re.compile(r"(?:fatal|failed): .*?=> (\{.*\})")
STEP_LINE = re.compile(r"vpsmith: step (\w+)\n?")


@dataclass(frozen=True)
class _Finished:
    """A finished operation as its result page reads it: the operation, its result and the installed reference."""

    operation: StreamingOperation
    result: object  # the `Outcome` of the operation, or None
    ref: PackageRef | None  # the installed reference of the package of the result

    def flag(self, name: str) -> bool:
        return bool(getattr(self.result, name, False))

    @property
    def shown(self) -> Shown:
        return self.operation.shown

    @property
    def kind(self) -> str | None:
        return getattr(self.result, "operation", None)

    @property
    def package_id(self) -> str | None:
        return getattr(self.result, "package_id", None)

    @property
    def version(self) -> str | None:
        return getattr(self.result, "version", None)

    @property
    def succeeded(self) -> bool:
        return self.operation.status == "success"

    @property
    def partial(self) -> bool:
        return not self.succeeded and self.flag("partial")

    @property
    def failed(self) -> bool:
        return not self.succeeded and not self.flag("partial")


def result_view(operation: StreamingOperation) -> dict:
    """The title, the state after the operation, the one primary next step, and the details of the result."""
    result, ws = operation.result, workspace()
    package_id = getattr(result, "package_id", None)
    finished = _Finished(operation, result, ws.installed_ref(package_id) if package_id else None)
    cause = getattr(result, "cause", None)
    return {
        "title": _title(finished),
        "tone": "ok" if finished.succeeded else "open" if finished.partial else "bad",
        "state": _state(finished),
        "error": _error(operation.error or getattr(result, "error", None)),
        "diagnosis": translated(BOOTSTRAP_HINTS[cause]) if cause else None,
        "next": _next_step(finished, cause),
        "steps": _steps(finished),
        "url": _address(finished, ws.state.target),
        "log_tail": _log_tail(ws, finished) if finished.kind == "logs" else None,
        "error_tail": None if finished.succeeded else "".join(list(operation.output.lines)[-ERROR_TAIL_LINES:]),
        "artifact": getattr(result, "artifact", None) or None,
        "secrets": _recovered_secrets(ws, finished)
        if finished.kind == "export-secrets" and finished.succeeded
        else None,
    }


def _address(finished: _Finished, target: TargetState | None) -> str | None:
    """The address of an app that the operation installed."""
    installed = finished.ref if finished.succeeded and finished.kind in {"apply", "restore"} else None
    return installed and app_url(installed, "core" if installed == target.core else "app")


def completion(operation_id: str, event: dict) -> dict:
    """The status and the error of the last message of an operation.

    If the message has no error, the error comes from the result.
    """
    payload = {"status": event["status"], "error": event["error"]}
    try:
        result = operation_registry().get(operation_id).result
    except OperationStreamError:
        return payload
    payload["error"] = payload["error"] or getattr(result, "error", None)
    return payload


def _title(finished: _Finished) -> str:
    names = {
        "package": finished.shown.package or finished.package_id or "",
        "version": finished.shown.version or finished.version or "",
    }
    state = SUCCEEDED if finished.succeeded else PARTIAL if finished.partial else FAILED
    return operation_title(finished.kind, names, state)


def _error(text: str | None) -> str | None:
    """The error of an operation. Of a failed Ansible task, only its message, as the playbook writes it."""
    task = FAILED_TASK.fullmatch(text or "")
    try:
        return str(json.loads(task[1])["msg"]) if task else translated(text)
    except (ValueError, KeyError, TypeError):
        return text


def _state(finished: _Finished) -> str:
    """What holds after the operation. Without a success, Studio keeps its state, but the target can be changed."""
    if finished.kind == "remove" and finished.flag("snapshot"):
        return _("Die Daten der App sind gesichert.")
    if finished.kind != "apply" or not finished.failed:
        return ""
    ref = finished.ref
    kept = _("Studio führt weiter {version}.", version=ref.version) if ref else ""
    touched = _("Der Server kann teilweise geändert sein.") if finished.flag("started") else ""
    return " ".join(part for part in (kept, touched) if part)


def _next_step(finished: _Finished, cause: str | None) -> tuple | None:
    """The step that helps after an operation without success: its label, its form action and the fields of the form.

    If Studio did not connect, a retry alone does not help. Without the sudo password, the retry stays.
    """
    if finished.succeeded:
        return None
    connection = {
        "host_key": (_("Host-Key zurücksetzen"), "/target/host-key-reset/plan", {}),
        "auth": (_("Verbindung testen"), "/target/test", {}),
        "unreachable": (_("Verbindung testen"), "/target/test", {}),
    }
    return connection.get(cause) or (_check_step(finished) if finished.partial else _retry_step(finished))


def _check_step(finished: _Finished) -> tuple | None:
    """The check again: the work is done, only the check failed."""
    if finished.kind == "snapshot-all":
        return _("Alle prüfen"), "/target/validate-all", {}
    return (_("Erneut prüfen"), f"/target/{finished.package_id}/validate", {}) if finished.package_id else None


def _retry_step(finished: _Finished) -> tuple | None:
    """The same operation again. An install starts with its review, with the same version and the same inputs."""
    if finished.kind == "apply":
        inputs = finished.shown.inputs or {}
        fields = {f"input_{name}": _field_value(value) for name, value in inputs.items()}
        fields.update(version=finished.version, form_name="apply")
        return _("Erneut versuchen"), f"/target/{finished.package_id}/plan/apply", fields
    action = getattr(finished.result, "retry_action", None)
    return (_("Erneut versuchen"), action, {}) if action else None


def _field_value(value: object) -> object:
    """The value of an input as its form sends it (`common.form_inputs`)."""
    if isinstance(value, bool):
        return "true" if value else ""
    return "" if value is None else value


def _steps(finished: _Finished) -> list[tuple[str, str]]:
    """The steps of a run that did not succeed, each as (label, "done", "failed" or "open")."""
    operation, steps = finished.operation, finished.shown.steps
    if finished.succeeded or not steps:
        return []
    started = [match[1] for line in operation.output.lines if (match := STEP_LINE.fullmatch(line))]
    # Studio makes the version before the run: without a step line, the step after it failed.
    failed = steps.index(started[-1]) if started and started[-1] in steps else int(steps[0] == "release")
    return [
        (
            step_label(name, finished.shown.version),
            "done" if index < failed else "failed" if index == failed else "open",
        )
        for index, name in enumerate(steps)
    ]


def _log_tail(ws: Workspace, finished: _Finished) -> str | None:
    path = ws.path / "logs" / f"{getattr(finished.result, 'operation_id', None)}.log"
    if not path.is_file():
        return None
    return "".join(path.read_text(encoding="utf-8", errors="replace").splitlines(True)[-LOG_TAIL_LINES:])


def _recovered_secrets(ws: Workspace, finished: _Finished) -> tuple[list, list, list]:
    """The labels of the secrets of an export, in three lists.

    The secrets that the export got back, the secrets that the administrator must set again, and the stored secrets
    that stay because the target has a different value.
    """
    try:
        labels = {spec.id: spec.label or spec.id for spec in ws.observe(finished.package_id, finished.version).secrets}
    except (PackageError, GitSyncError, WorkspaceError):
        labels = {}
    result = finished.result
    groups = (result.recovered, result.unavailable, result.kept)
    return tuple([labels.get(item, item) for item in ids] for ids in groups)
