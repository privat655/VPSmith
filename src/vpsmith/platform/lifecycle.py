from dataclasses import dataclass, replace
from pathlib import Path

from .ansible import AnsibleTarget, PlaybookContext, run_automation
from .manifest import ModulePackage, PackageError, load_package, resolve_inputs
from .model import PackageRef, State, TargetState
from .runner import OperationContext, OperationResult, RunnerError, check_installed_paths, run_operation
from .secrets import delete_secret_values, load_optional_secrets, merge_secret_values
from .state import load_state, save_state
from .tools import step

APP_OPERATIONS = frozenset({"apply", "validate", "start", "stop", "restart", "remove"})


class LifecycleError(RuntimeError):
    """An Application Module lifecycle operation is not valid for the current target state."""


@dataclass(frozen=True, slots=True)
class LifecyclePlan:
    operation: str
    package_id: str
    package_version: str
    steps: tuple[str, ...]
    inputs: tuple[tuple[str, object], ...] = ()
    delete_secrets: tuple[str, ...] = ()

    @property
    def input_values(self) -> dict[str, object]:
        return dict(self.inputs)


@dataclass(frozen=True, slots=True)
class LifecycleResult:
    operation: str
    status: str
    steps: tuple[OperationResult, ...]


class ApplicationLifecycle:
    def __init__(
        self,
        data_dir: Path,
        target: AnsibleTarget,
        *,
        operation_runner=run_operation,
        output_callback=None,
    ):
        self.data_dir = Path(data_dir)
        self.target = target
        self.operation_runner = operation_runner
        self.output_callback = output_callback

    def plan(self, package: ModulePackage, operation: str, *, inputs=None, use_saved_inputs=True) -> LifecyclePlan:
        _require_app(package)
        if operation not in APP_OPERATIONS:
            raise LifecycleError(f"unsupported application operation: {operation}")
        state = load_state(self.data_dir)
        if operation in {"apply", "remove"}:
            _check_paths(self.data_dir, state, package)
        if operation == "apply":
            supplied = dict(inputs or {})
            _require_core(state.target, package)
            _require_apps(state.target, package)
            effective = _apply_inputs(state, package, supplied, use_saved_inputs=use_saved_inputs)
            return LifecyclePlan(
                operation,
                package.id,
                package.version,
                ("apply", "validate"),
                tuple(sorted(effective.items())),
            )

        installed = _require_installed(state, package)
        if inputs:
            raise LifecycleError(f"{operation} uses saved application inputs; new inputs are only accepted by apply")
        delete_secrets = _removable_secrets(self.data_dir, state, package) if operation == "remove" else ()
        return LifecyclePlan(
            operation, package.id, package.version, (operation,), tuple(installed.inputs), delete_secrets
        )

    def run(
        self,
        package: ModulePackage,
        operation: str,
        *,
        inputs=None,
        destructive_confirmed: bool = False,
    ) -> LifecycleResult:
        plan = self.plan(package, operation, inputs=inputs)
        if operation == "remove" and not destructive_confirmed:
            raise LifecycleError("remove requires destructive confirmation")

        if operation == "apply":
            return self._apply(package, plan)
        result = self._run(package, operation, plan.input_values)
        if operation == "remove" and result.status == "success":
            self._purge(package, plan)
        return LifecycleResult(operation, result.status, (result,))

    def _apply(self, package: ModulePackage, plan: LifecyclePlan) -> LifecycleResult:
        """Apply the release. Then validate it if the apply is a success."""
        applied = self._run(package, "apply", plan.input_values)
        if applied.status != "success":
            return LifecycleResult("apply", "failed", (applied,))
        if self.output_callback is not None:
            self.output_callback(step("check"))
        validated = self._run(package, "validate", plan.input_values)
        status = "success" if validated.status == "success" else "failed"
        return LifecycleResult("apply", status, (applied, validated))

    def _purge(self, package: ModulePackage, plan: LifecyclePlan) -> None:
        """Delete the data of the app on the target and the secrets of the plan. Then remove the app from the state."""
        if package.persistent_paths:
            run_automation(
                PlaybookContext(self.data_dir, self.target, self.output_callback),
                "delete_paths.yml",
                {"vpsmith_persistent_paths": list(package.persistent_paths)},
            )
        deleted = load_optional_secrets(self.data_dir, package.id, plan.delete_secrets)
        state = load_state(self.data_dir)
        try:
            delete_secret_values(self.data_dir, package.id, plan.delete_secrets)
            apps = tuple(app for app in state.target.apps if app.id != package.id)
            save_state(self.data_dir, replace(state, target=replace(state.target, apps=apps)))
        except BaseException:
            self._restore(state, package.id, deleted)
            raise

    def _restore(self, state: State, package_id: str, secrets: dict[str, str]) -> None:
        """Write the state and the secrets again as they were before the remove.

        Raise `LifecycleError` if this is not possible.
        """
        try:
            try:
                # The state file can be new when the sync of its folder gives an error.
                if load_state(self.data_dir) != state:
                    save_state(self.data_dir, state)
            finally:
                merge_secret_values(self.data_dir, package_id, secrets)
        except BaseException as exc:
            raise LifecycleError("remove recovery failed; preserve the project workspace before restarting") from exc

    def _run(self, package: ModulePackage, operation: str, inputs: dict[str, object]) -> OperationResult:
        context = OperationContext(self.data_dir, self.target, output_callback=self.output_callback)
        return self.operation_runner(context, package, operation, inputs)


def _require_app(package: ModulePackage) -> None:
    if package.kind != "app":
        raise LifecycleError(f"application lifecycle requires kind app, got {package.kind}")


def _check_paths(data_dir: Path, state: State, package: ModulePackage) -> None:
    try:
        check_installed_paths(data_dir, state, package.id, package.persistent_paths)
    except RunnerError as exc:
        raise LifecycleError(str(exc)) from exc


def _apply_inputs(
    state: State, package: ModulePackage, supplied: dict[str, object], *, use_saved_inputs=True
) -> dict[str, object]:
    existing = _installed_ref(state, package.id)
    previous = existing.input_values if existing and use_saved_inputs else {}
    try:
        return resolve_inputs(package, supplied, previous)
    except PackageError as exc:
        raise LifecycleError(str(exc)) from exc


def _require_core(target: TargetState | None, package: ModulePackage) -> None:
    if target is None or target.core is None:
        raise LifecycleError(f"application {package.id} cannot be applied: no core is installed")
    if target.core.id != package.core:
        raise LifecycleError(
            f"application {package.id} requires core {package.core}, installed core is {target.core.id}"
        )


def _require_apps(target: TargetState, package: ModulePackage) -> None:
    if package.id in package.requires:
        raise LifecycleError(f"application {package.id} cannot require itself")
    installed_ids = {app.id for app in target.apps}
    missing = [required for required in package.requires if required not in installed_ids]
    if missing:
        raise LifecycleError(f"application {package.id} requires missing app {missing[0]}")


def _require_installed(state: State, package: ModulePackage) -> PackageRef:
    """The installed reference of the package. Raise `LifecycleError` if this version of it is not installed."""
    installed = _installed_ref(state, package.id)
    if installed is None:
        raise LifecycleError(f"application {package.id} is not installed")
    if installed.version != package.version:
        raise LifecycleError(
            f"application {package.id} installed version is {installed.version}, not {package.version}"
        )
    return installed


def _installed_ref(state: State, package_id: str) -> PackageRef | None:
    if state.target is None:
        return None
    return next((app for app in state.target.apps if app.id == package_id), None)


def _removable_secrets(data_dir: Path, state: State, removed: ModulePackage) -> tuple[str, ...]:
    """The secrets that a remove deletes. Raise `LifecycleError` if an installed app requires the removed app."""
    for ref in state.target.apps:
        if ref.id == removed.id:
            continue
        package_root = Path(data_dir) / "releases" / ref.id / ref.version
        try:
            dependent = load_package(package_root)
        except (PackageError, OSError, KeyError, TypeError, ValueError) as exc:
            raise LifecycleError(f"cannot inspect installed package {ref.id}@{ref.version}") from exc
        if removed.id in dependent.requires:
            raise LifecycleError(f"cannot remove {removed.id}: required by installed application {ref.id}")
    # Its safety points still need these values when the app is installed again. Keeping them in the
    # existing secret store also preserves generated keys; recreating one would strand encrypted data.
    return () if removed.persistent_paths else tuple(spec.id for spec in removed.secrets)
