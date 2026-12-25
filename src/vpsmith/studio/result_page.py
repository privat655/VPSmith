"""The result of a target operation: the result page and the last message of the live view."""

from dataclasses import dataclass

from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.model import PackageRef
from vpsmith.platform.operations import OperationStreamError
from vpsmith.platform.releases import version_key
from vpsmith.platform.workspace import Workspace, WorkspaceError

from .common import operation_registry, workspace

LOG_TAIL_LINES = 200
# The step that helps if an operation did not connect (`Outcome.cause`). Without the sudo password, the retry stays.
FAILURE_STEPS = {
    "host_key": ("Host-Key-Reset planen", "/target/host-key-reset/plan"),
    "auth": ("Verbindungstest", "/target/test"),
    "unreachable": ("Verbindungstest", "/target/test"),
}


@dataclass(frozen=True)
class _Finished:
    """A finished operation as its result page reads it: the result, the status and the installed reference."""

    result: object  # the `Outcome` of the operation, or None
    status: str
    ref: PackageRef | None  # the installed reference of the package of the result

    def flag(self, name: str) -> bool:
        return bool(getattr(self.result, name, False))

    @property
    def package_id(self) -> str | None:
        return getattr(self.result, "package_id", None)

    @property
    def version(self) -> str | None:
        return getattr(self.result, "version", None)

    @property
    def succeeded(self) -> bool:
        return self.status == "success"

    @property
    def validate_again(self) -> tuple[str, str]:
        return "Prüfung wiederholen", f"/target/{self.package_id}/validate"


def result_view(operation) -> dict:
    """The state after the operation, the one primary next step, and the details of the result."""
    result, ws = operation.result, workspace()
    kind, package_id = getattr(result, "operation", None), getattr(result, "package_id", None)
    finished = _Finished(result, operation.status, ws.installed_ref(package_id) if package_id else None)
    view = {
        "state": None,
        "next": None,
        "log_tail": None,
        "artifact": None,
        "secrets": None,
        "partial": "Teilweise: angewendet, Prüfung fehlgeschlagen",
        "diagnosis": None,
        **_STATES.get(kind, _no_state)(finished),
    }
    _add_help(view, finished)
    log_id = getattr(result, "operation_id", None)
    if kind == "logs" and log_id:
        view["log_tail"] = _log_tail(ws, log_id)
    view["artifact"] = getattr(result, "artifact", None) or None
    if kind == "export-secrets" and finished.succeeded:
        view["secrets"] = _recovered_secrets(ws, finished)
    return view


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


def _add_help(view: dict, finished: _Finished) -> None:
    """Add the diagnosis and its step if Studio did not connect.

    If the operation did not succeed and the view has no next step, add the retry.
    """
    cause = getattr(finished.result, "cause", None)
    if cause:  # A retry alone does not help.
        view["diagnosis"] = BOOTSTRAP_HINTS[cause]
        view["next"] = FAILURE_STEPS.get(cause, view["next"])
    if view["next"] is None and not finished.succeeded:
        action = getattr(finished.result, "retry_action", None)
        view["next"] = ("Erneut ausführen", action) if action else None


def _log_tail(ws: Workspace, log_id: str) -> str | None:
    path = ws.path / "logs" / f"{log_id}.log"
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


def _no_state(_finished: _Finished) -> dict:
    return {}


def _apply_state(finished: _Finished) -> dict:
    """The state after an apply. Studio keeps its state, but an apply that started can change the target."""
    package_id, version, ref = finished.package_id, finished.version, finished.ref
    if finished.succeeded:
        return {"state": f"{package_id} {version} ist installiert und geprüft."}
    if finished.flag("partial"):
        return {
            "state": f"{package_id} {version} wurde angewendet, die Prüfung schlug fehl.",
            "next": finished.validate_again,
        }
    touched = " Das Anwenden hatte begonnen; der VPS kann teilweise geändert sein." if finished.flag("started") else ""
    if ref is None:
        return {"state": f"{package_id} gilt nicht als installiert.{touched} Anwenden lässt sich wiederholen."}
    if ref.version != version:
        return {"state": _kept_version(finished, touched)}
    return {
        "state": f"Änderung nicht angewendet. Studio führt {package_id} {version} mit den bisherigen Werten.{touched}"
    }


def _kept_version(finished: _Finished, touched: str) -> str:
    """The state if the apply of a different version did not succeed. Studio keeps the installed version."""
    ref, version = finished.ref, finished.version
    change = "Zurück" if version_key(version) < version_key(ref.version) else "Update"
    way_back = (
        " Rückweg: der Sicherheitspunkt von vor dem Update unter Sicherungen."
        if finished.flag("snapshot")
        else f" Rückweg: {ref.version} unter „Konfiguration ändern“ erneut anwenden."
    )
    return (
        f"{change} auf {version} fehlgeschlagen. Studio führt weiter {finished.package_id} {ref.version} als installiert."
        + touched
        + way_back
    )


def _snapshot_state(finished: _Finished) -> dict:
    """The state if the safety point is there, but the package does not operate after it or does not pass its check."""
    package_id = finished.package_id
    state = (
        f"Der Sicherheitspunkt von {package_id} ist erstellt, aber {package_id} läuft danach nicht "
        "oder besteht die Prüfung nicht."
    )
    return _partial_snapshot(finished, state, finished.validate_again)


def _snapshot_all_state(finished: _Finished) -> dict:
    """The state if the safety points are there, but not all packages operate after them."""
    state = "Die Sicherheitspunkte sind erstellt, aber nicht jedes Package läuft danach wieder."
    return _partial_snapshot(finished, state, ("Alle prüfen", "/target/validate-all"))


def _partial_snapshot(finished: _Finished, state: str, next_step: tuple[str, str]) -> dict:
    if not finished.flag("partial"):
        return {}
    return {"partial": "Teilweise: gesichert, Neustart oder Prüfung fehlgeschlagen", "state": state, "next": next_step}


def _remove_state(finished: _Finished) -> dict:
    package_id = finished.package_id
    state = f"{package_id} ist entfernt." if finished.ref is None else f"{package_id} bleibt installiert."
    kept = " Seine Daten liegen als Sicherheitspunkt unter Sicherungen." if finished.flag("snapshot") else ""
    return {"state": state + kept}


def _restore_state(finished: _Finished) -> dict:
    if not finished.succeeded:
        return {}
    kept = (
        " Der vorherige Stand liegt als neuer Sicherheitspunkt unter Sicherungen." if finished.flag("snapshot") else ""
    )
    return {"state": f"{finished.package_id} läuft wieder mit den Daten des Sicherheitspunkts." + kept}


def _bootstrap_state(finished: _Finished) -> dict:
    return {"state": "Bootstrap geprüft. Als Nächstes wendest du den Core an."} if finished.succeeded else {}


def _ssh_key_state(finished: _Finished) -> dict:
    """The SSH key that Studio uses now, and if the key before it is still on the VPS."""
    if finished.succeeded:
        state = (
            "Studio verbindet sich jetzt mit dem neuen SSH-Schlüssel; der bisherige ist vom VPS ausgetragen. "
            "Exportiere unter „Sicherungen“ eine frische Projektdatei."
        )
    elif finished.flag("partial"):
        state = "Studio nutzt den neuen SSH-Schlüssel; der bisherige ist noch auf dem VPS eingetragen."
    else:
        state = "Studio nutzt weiter den bisherigen SSH-Schlüssel."
    return {"partial": "Teilweise: neuer Schlüssel aktiv, bisheriger noch eingetragen", "state": state}


def _move_state(finished: _Finished) -> dict:
    """The state after the move to a new connection to the same server."""
    if not finished.succeeded:
        return {}
    return {"state": f"Derselbe Server ist bestätigt; Studio verwaltet ihn jetzt über {workspace().target.host}."}


_STATES = {
    "apply": _apply_state,
    "snapshot": _snapshot_state,
    "snapshot-all": _snapshot_all_state,
    "remove": _remove_state,
    "restore": _restore_state,
    "bootstrap": _bootstrap_state,
    "ssh-key-rotate": _ssh_key_state,
    "move-connection": _move_state,
}
