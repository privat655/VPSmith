import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from .ansible import AnsibleTarget, PlaybookContext, run_playbook
from .checks import ModelError
from .history import HistoryEntry, append_history, open_log, write_log
from .manifest import ModulePackage, PackageError, load_package, paths_overlap
from .model import PackageRef, State, TargetState
from .releases import release_tag
from .secrets import SecretsError, load_secrets, redact_output
from .state import load_state, save_state
from .tools import run, shorten

OPERATIONS = frozenset({"apply", "validate", "start", "stop", "restart", "logs", "remove", "backup", "export-secrets"})


class RunnerError(RuntimeError):
    """A requested module operation cannot be started safely."""


@dataclass(frozen=True, slots=True)
class OperationResult:
    operation_id: str
    operation: str
    status: str
    exit_code: int | None
    log_path: Path
    error: str | None = None


@dataclass(frozen=True, slots=True)
class OperationContext:
    """The project folder and the target of the operations, and the functions that they use. Tests give fakes.

    `output_callback` gets the redacted output of a playbook (refer to `_Output`).
    """

    data_dir: Path
    target: AnsibleTarget
    output_callback: Callable | None = None
    secret_loader: Callable = load_secrets
    execute: Callable = run


def run_operation(
    context: OperationContext, package: ModulePackage, operation: str, inputs: dict | None = None
) -> OperationResult:
    """Do one playbook of a package on the target. Callers hold the target lock of `OperationRegistry`."""
    if operation not in OPERATIONS:
        raise RunnerError(f"unsupported operation: {operation}")
    inputs = dict(inputs or {})
    _require_catalog_release(context.data_dir, package)
    applied_state = plan_apply_state(context.data_dir, package, inputs) if operation == "apply" else None
    record = _Record.start(context.data_dir, package, operation)
    if not record.playbook.is_file():
        return record.finish_unstarted("unsupported", "operation unsupported", "")
    try:
        secrets = _operation_secrets(context, package, operation)
    except SecretsError:
        return record.finish_unstarted(
            "failed", "could not load operation secrets", "vpsmith: could not load operation secrets\n"
        )
    returncode, output = _play(context, record, inputs, secrets)
    # Exit code 0 means that the target has the release, also if secret output makes the operation a failure.
    if returncode == 0 and operation == "apply":
        save_state(context.data_dir, applied_state)
    return record.finish(output.status(returncode), returncode, output.error(returncode))


def plan_apply_state(data_dir: Path, package: ModulePackage, inputs: dict) -> State:
    """Validate the Core gate and prospective state without running target code."""
    state = load_state(data_dir)
    target = state.target
    if target is None:
        raise RunnerError("target state is not configured")
    if package.kind == "core":
        _check_core_gate(target, package)
    check_installed_paths(data_dir, state, package.id, package.persistent_paths)
    try:
        ref = PackageRef.with_inputs(package.id, package.version, package.release_tag, inputs)
    except ModelError as exc:
        raise RunnerError(str(exc)) from exc
    if package.kind == "core":
        return replace(state, target=replace(target, desired_core=ref, core=ref))
    return replace(state, target=_with_app(target, ref))


def check_installed_paths(data_dir: Path, state: State, package_id: str, paths: tuple[str, ...]) -> None:
    """Check path ownership against installed releases, never working packages."""
    if not paths:
        return
    target = state.target
    if target is None:
        raise RunnerError("target state is not configured")
    for ref in (() if target.core is None else (target.core,)) + target.apps:
        if ref.id != package_id:
            _check_overlaps(paths, _installed_release(data_dir, ref))


@dataclass(frozen=True, slots=True)
class _Record:
    """The log and the history entry of one operation."""

    data_dir: Path
    package: ModulePackage
    operation: str
    operation_id: str
    started_at: datetime
    started_mono: float

    @classmethod
    def start(cls, data_dir: Path, package: ModulePackage, operation: str) -> "_Record":
        """The record of an operation that starts now."""
        return cls(data_dir, package, operation, uuid.uuid4().hex, datetime.now(UTC), time.monotonic())

    @property
    def playbook(self) -> Path:
        return self.package.path / "ansible" / f"{self.operation}.yml"

    def finish_unstarted(self, status: str, error: str, log_text: str) -> OperationResult:
        """Finish an operation if its playbook did not start. `log_text` becomes its log."""
        write_log(self.data_dir, self.operation_id, log_text)
        return self.finish(status, None, error)

    def finish(self, status: str, exit_code: int | None, error: str | None) -> OperationResult:
        """Write the history entry and give the result."""
        log_path = self.data_dir / "logs" / f"{self.operation_id}.log"
        append_history(
            self.data_dir,
            HistoryEntry(
                operation_id=self.operation_id,
                operation=self.operation,
                package_id=self.package.id,
                package_version=self.package.version,
                status=status,
                exit_code=exit_code,
                log_path=f"logs/{log_path.name}",
                error=error,
                started_at=self.started_at.isoformat(),
                duration_seconds=round(time.monotonic() - self.started_mono, 1),
            ),
        )
        return OperationResult(self.operation_id, self.operation, status, exit_code, log_path, error)


# Ansible writes this line before the failure line of a task. It never has the result, thus no hidden value.
TASK_ERROR = re.compile(r"\[ERROR\]: Task failed: (?:(?:Action|Module) failed: )?(.+)")
TASK_NAME = re.compile(r"(?:TASK|RUNNING HANDLER) \[(.+)\] \*+")
FAILURE_RESULT = re.compile(r"(?:fatal|failed): .*?=> (\{.*\})")
# These messages do not tell what failed: a task that fails only by `failed_when` has none.
SILENT_MESSAGES = ("", "non-zero return code")


@dataclass(slots=True)
class _Output:
    """The output of a playbook. The log gets the redacted text, and `callback` gets it with long lines made short.

    The output of a secrets recovery can contain secret values that the project does not have yet.
    Thus the log and `callback` get none of it.
    """

    log: TextIO
    secrets: dict
    callback: Callable | None
    withheld: bool
    leaked: bool = False
    last_line: str | None = None
    # The Ansible failure line tells the cause of a failure. The PLAY RECAP after it only counts the failures.
    failure_line: str | None = None
    # The message of the failed task. The failure line has none when `no_log` hides the result, and an `assert`
    # prints its result over more than one line.
    failure_message: str | None = None
    task: str = ""

    def emit(self, raw: str) -> None:
        if self.withheld:
            return
        text, contains_secret = redact_output(raw, self.secrets)
        self.leaked = self.leaked or contains_secret
        shown = shorten(text)
        stripped = shown.strip()
        if stripped:
            self.last_line = stripped
        self._note_failure(stripped)
        self.log.write(text)
        self.log.flush()
        if self.callback is not None:
            self.callback(shown)

    def _note_failure(self, line: str) -> None:
        if name := TASK_NAME.fullmatch(line):
            self.task = name[1]
        elif message := TASK_ERROR.match(line):
            self.failure_message = message[1]
        elif line.startswith(("fatal:", "failed:")):
            hidden = line.endswith("=> {") or '"censored":' in line
            self.failure_line = self.failure_message if hidden and self.failure_message else line
            self._name_silent_failure()

    def _name_silent_failure(self) -> None:
        """If the failure line has no message, take the name of its task and the last line of its command."""
        found = FAILURE_RESULT.fullmatch(self.failure_line)
        try:
            result = json.loads(found[1]) if found else {}
        except ValueError:
            return
        if self.task and result.get("msg") in SILENT_MESSAGES:
            output = str(result.get("stderr") or result.get("stdout") or "").strip().splitlines()
            self.failure_line = f"{self.task}: {output[-1]}" if output else self.task

    def status(self, returncode: int) -> str:
        return "success" if returncode == 0 and not self.leaked else "failed"

    def error(self, returncode: int) -> str | None:
        if self.withheld and returncode:
            return f"secrets recovery failed with exit code {returncode}"
        if self.leaked:
            return "package emitted secret output"
        return (self.failure_line or self.last_line) if returncode else None


def _require_catalog_release(data_dir: Path, package: ModulePackage) -> None:
    """Raise `RunnerError` if the package is not a Git release from the release catalog of the project."""
    if package.release_tag != release_tag(package.id, package.version) or not package.release_commit:
        raise RunnerError("package is not a verified Git release")
    expected = data_dir / "releases" / package.id / package.version
    if package.path.resolve() != expected.resolve():
        raise RunnerError("package is not loaded from the data directory catalog")
    try:
        canonical = load_package(expected)
    except (PackageError, OSError, KeyError, TypeError) as exc:
        raise RunnerError("package is not loaded from the data directory catalog") from exc
    if (canonical.id, canonical.version, canonical.kind) != (package.id, package.version, package.kind):
        raise RunnerError("package is not loaded from the data directory catalog")


def _operation_secrets(context: OperationContext, package: ModulePackage, operation: str) -> dict:
    """The secret values of the operation. A secrets recovery gets none."""
    if not package.secrets or operation == "export-secrets":
        return {}
    return context.secret_loader(context.data_dir, package.id, (spec.id for spec in package.secrets))


def _play(context: OperationContext, record: _Record, inputs: dict, secrets: dict) -> tuple[int, _Output]:
    """Do the playbook of the record on the target. Give its exit code and its output."""
    withheld = record.operation == "export-secrets"
    with open_log(context.data_dir, record.operation_id) as log:
        if withheld:
            log.write("vpsmith: secrets recovery output is withheld\n")
        output = _Output(log, secrets, context.output_callback, withheld)
        try:
            completed = run_playbook(
                PlaybookContext(context.data_dir, context.target, output.emit, execute=context.execute),
                record.playbook,
                inputs,
                secrets,
            )
        except Exception:
            output.emit("vpsmith: target execution or output processing failed\n")
            raise
        if output.leaked:
            log.write("vpsmith: package emitted secret output\n")
    return completed.returncode, output


def _check_core_gate(target: TargetState, package: ModulePackage) -> None:
    """Raise `RunnerError` if the target cannot get an apply of this Core release."""
    core = target.core
    if core is not None and core.id != package.id:
        raise RunnerError("core id change is not supported")
    if not target.bootstrap_complete:
        raise RunnerError("Core apply requires a successful cloud-init bootstrap check")
    # Any release of the Core that the Cloud-init came from can come first.
    # A new VPS is not necessary for a fixed release.
    desired = target.desired_core if core is None else None
    if desired is not None and desired.id != package.id:
        raise RunnerError(f"first Core apply must use the Core the Cloud-init came from ({desired.id})")


def _with_app(target: TargetState, ref: PackageRef) -> TargetState:
    """The target with `ref` in place of the app with the same id, or with `ref` as a new last app."""
    apps = {app.id: app for app in target.apps}
    apps[ref.id] = ref
    return replace(target, apps=tuple(apps.values()))


def _installed_release(data_dir: Path, ref: PackageRef) -> ModulePackage:
    """The installed release of `ref`. Raise `RunnerError` if Studio cannot read it or it does not agree with `ref`."""
    try:
        installed = load_package(Path(data_dir) / "releases" / ref.id / ref.version)
        if installed.id != ref.id or installed.version != ref.version:
            raise PackageError("installed release manifest does not match state")
    except (PackageError, OSError, KeyError, TypeError, ValueError) as exc:
        raise RunnerError(f"cannot inspect installed package {ref.id}@{ref.version}") from exc
    return installed


def _check_overlaps(paths: tuple[str, ...], installed: ModulePackage) -> None:
    """Raise `RunnerError` if a path of `paths` overlaps a persistent path of the installed release."""
    for path in paths:
        for owned in installed.persistent_paths:
            if paths_overlap(path, owned):
                raise RunnerError(
                    f"persistent path {path} overlaps installed package {installed.id}@{installed.version}: {owned}"
                )
