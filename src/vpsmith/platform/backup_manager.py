import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .ansible import AnsibleError, AnsibleTarget, PlaybookContext, run_automation
from .backup import (
    DEFAULT_TOOLS,
    BackupError,
    BackupStore,
    BackupTools,
    RestoredUnhealthy,
    SnapshotInfo,
    SnapshotUnhealthy,
)
from .lifecycle import ApplicationLifecycle, LifecycleError
from .manifest import ModulePackage, PackageError, load_package, resolve_inputs
from .model import PackageRef, State
from .runner import OperationContext, RunnerError, check_installed_paths, plan_apply_state
from .secrets import SecretsError, load_optional_secrets, load_secrets, merge_secret_values
from .state import StateError, load_state
from .tools import step

FROM_RUNNING_SERVICES = "the backup reads the data of running services."


@dataclass(frozen=True, slots=True)
class SecretExportResult:
    recovered: tuple[str, ...]
    unavailable: tuple[str, ...]
    kept: tuple[str, ...] = ()  # stored secrets with a different value on the target: the stored value stays


@dataclass(frozen=True, slots=True)
class RestorePlan:
    info: SnapshotInfo
    package: ModulePackage
    current: ModulePackage
    inputs: dict
    replace_paths: tuple[str, ...]

    @property
    def scope(self) -> dict:
        return {
            "replace_paths": list(self.replace_paths),
            "release_commit": self.package.release_commit,
            "current_commit": self.current.release_commit,
        }


class BackupManager(BackupStore):
    """The backup steps of one project on its target: safety points, restores, app exports and recovered secrets."""

    def __init__(
        self, data_dir: Path, target: AnsibleTarget | None, *, backups: Path, tools: BackupTools = DEFAULT_TOOLS
    ):
        super().__init__(data_dir, backups=backups, tools=tools)
        self.target = target

    def create(self, package: ModulePackage, *, inputs=None, cause: str = "manual") -> Path:
        """Create the safety point of the persistent paths. It is available when its full archive is there.

        If the package does not start again or its validation is not a success, the safety point stays. The data
        of a package with a problem must be safe before its repair. Before an update, the problem is a note,
        because the update is the repair. Else, `SnapshotUnhealthy` tells the problem.
        """
        package = self._canonical(package)
        inputs = dict(inputs) if inputs is not None else self._saved_inputs(package.id)
        stopped = bool(package.persistent_paths) and self._stop(package, inputs, "the backup", FROM_RUNNING_SERVICES)
        with self._started_on_failure(package, inputs, stopped):
            destination = self._take_snapshot(package, inputs, cause)
        problem = self._health_problem(package, inputs, stopped)
        if problem and cause != "update":
            raise SnapshotUnhealthy(f"{package.id} {package.version} {problem}; the backup stays.")
        if problem:
            self._note(f"vpsmith: {package.id} {package.version} {problem}; the backup stays and the update follows.\n")
        return destination

    def _health_problem(self, package: ModulePackage, inputs: dict, stopped: bool) -> str | None:
        """The problem of the package after a safety point, or `None`.

        The package does not start again, or its validation is not a success.
        """
        if stopped and not self._operate(package, "start", inputs):
            return "did not start again after the backup"
        if not self._operate(package, "validate", inputs):
            return "did not pass its check after the backup"
        return None

    def preserve(self, package: ModulePackage) -> Path:
        """Save the data of the package as a safety point before a remove.

        A failure starts the stopped package again.
        """
        package = self._canonical(package)
        inputs = self._saved_inputs(package.id)
        stopped = self._stop(package, inputs, "the remove", FROM_RUNNING_SERVICES)
        return self._save_current(package, inputs, stopped)

    def _stop(self, package: ModulePackage, inputs: dict, before: str, unstopped: str | None) -> bool:
        """Stop the package before `before`: a safety point, a restore or a remove. Give `True` if it stopped.

        A package without stop.yml does not stop. Then the output gets the note `unstopped`, if there is one.
        """
        if not self._has_playbook(package, "stop"):
            if unstopped:
                self._note(f"vpsmith: {package.id} has no stop.yml; {unstopped}\n")
            return False
        if not self._operate(package, "stop", inputs):
            raise BackupError(f"{package.id} did not stop before {before}")
        return True

    @contextmanager
    def _started_on_failure(self, package: ModulePackage, inputs: dict, stopped: bool, skipped: str | None = None):
        """If the block raises an exception, start the stopped services of the package again.

        With `skipped`, a `BackupError` of the block then tells `skipped`, the step that did not occur.
        """
        try:
            yield
        except BaseException as exc:
            if stopped:
                self._operate(package, "start", inputs)
            if skipped is not None and isinstance(exc, BackupError):
                raise BackupError(f"The backup of the current state failed, {skipped}: {exc}") from exc
            raise

    def _save_current(self, package: ModulePackage, inputs: dict, stopped: bool, keep: str | None = None) -> Path:
        """Save the data that a remove or the restore of the safety point `keep` replaces as a safety point.

        A failure starts the stopped services again. A `BackupError` then tells the step that did not occur.
        """
        skipped = "nothing was removed" if keep is None else "the restore did not run"
        with self._started_on_failure(package, inputs, stopped, skipped):
            destination = self._take_snapshot(self._canonical(package), inputs, "manual", keep)
        self._note(f"vpsmith: current state of {package.id} backed up ({destination.name})\n")
        return destination

    def _take_snapshot(self, package: ModulePackage, inputs: dict, cause: str, keep: str | None = None) -> Path:
        """Archive the persistent paths of the package and publish the archive as a safety point."""
        self.internal_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        destination = self.internal_dir / f"{package.id}-{package.version}-{uuid.uuid4().hex}.tar.age"
        with tempfile.TemporaryDirectory(prefix="vpsmith-snapshot-", dir=self.data_dir) as temporary:
            work = Path(temporary)
            self._archive_storage(package, work / "storage.tar.zst")
            plain, manifest = self._assemble(work, package, inputs, cause)
            staged = self._encrypt(plain, destination)
        self._publish(destination, staged, manifest, keep)
        return destination

    def _archive_storage(self, package: ModulePackage, storage: Path) -> None:
        """Write the persistent paths of the package to the archive `storage`. Then examine the archive."""
        if package.persistent_paths:
            self._run_automation(
                "backup.yml",
                {
                    "vpsmith_persistent_paths": list(package.persistent_paths),
                    "vpsmith_archive_local": str(storage),
                },
            )
        else:
            self._command(
                ["tar", "--zstd", "-cf", str(storage), "--files-from", "/dev/null"],
                "could not create empty internal snapshot",
            )
        self._validate_storage_archive(storage, package.persistent_paths)

    def restore(
        self, artifact: Path, *, expected_package_id: str | None = None, expected_scope=None, save_current=False
    ) -> ModulePackage:
        """Restore the safety point `artifact`: stop the package, replace its data, apply its release and validate it.

        Before the stop, the restore plans again and compares the plan with the accepted plan. With `save_current`,
        a safety point first keeps the data that the restore replaces. The retention keeps `artifact` meanwhile.
        """
        with tempfile.TemporaryDirectory(prefix="vpsmith-restore-", dir=self.data_dir) as temporary:
            root = Path(temporary)
            plan = self._plan_again(artifact, root, expected_package_id, expected_scope)
            storage = root / "storage.tar.zst"
            self._validate_storage_archive(storage, plan.package.persistent_paths)
            inputs = self._saved_inputs(plan.current.id)
            unstopped = "the restore replaces the data of running services." if plan.replace_paths else None
            stopped = self._stop(plan.current, inputs, "the restore", unstopped)
            saved = ""
            if save_current and plan.current.persistent_paths:
                self._note(step("backup"))
                self._save_current(plan.current, inputs, stopped, Path(artifact).name)
                saved = " The previous state is kept as a backup."
            self._note(step("restore"))
            if plan.replace_paths:
                self._replace_data(plan, storage, stopped, saved)
            self._note(step("install"))
            self._apply_restored_release(plan.package, plan.inputs, replaced=bool(plan.replace_paths), saved=saved)
            return plan.package

    def _plan_again(self, artifact: Path, root: Path, expected_package_id: str | None, expected_scope) -> RestorePlan:
        """Unpack the safety point to `root` and plan its restore again.

        Raise `BackupError` if the package or the scope is not the same as in the accepted plan.
        """
        self._extract_snapshot(artifact, root)
        manifest = self._read_manifest(root / "manifest.json")
        if expected_package_id is not None and manifest["package_id"] != expected_package_id:
            raise BackupError("internal snapshot package does not match the restore plan")
        plan = self._restore_plan(Path(artifact), manifest)
        if expected_scope is not None and plan.scope != expected_scope:
            raise BackupError("restore scope changed since the restore plan")
        return plan

    def _replace_data(self, plan: RestorePlan, storage: Path, stopped: bool, saved: str) -> None:
        """Replace the paths of the plan with the data of the safety point.

        A failure tells the state on the target, because the restore does not roll back.
        """
        try:
            self._run_automation(
                "restore.yml",
                {
                    "vpsmith_persistent_paths": list(plan.replace_paths),
                    # The target extracts only the paths that the release of the safety point declares.
                    "vpsmith_archive_paths": list(plan.package.persistent_paths),
                    "vpsmith_archive_local": str(storage),
                },
            )
        except BackupError as exc:
            running = "is stopped" if stopped else "still runs"
            raise BackupError(
                f"{exc}. {plan.current.id} {running}, and its paths can be partly deleted; "
                f"restore again, it replaces them completely.{saved}"
            ) from exc

    def _apply_restored_release(self, package: ModulePackage, inputs: dict, *, replaced: bool, saved: str) -> None:
        if not self._operate(package, "apply", inputs):
            state = f"{package.id} may not run"
            if replaced:
                state = f"the data is already replaced, {package.id} may not run"
            raise BackupError(f"The install during the restore of {package.id} failed: {state}; restore again.{saved}")
        self._note(step("check"))
        if not self._operate(package, "validate", inputs):
            raise RestoredUnhealthy(
                f"The check after the restore of {package.id} failed: the data and version {package.version} are "
                f"restored, only the check failed.{saved}"
            )

    def plan_restore(self, artifact: Path) -> RestorePlan:
        return self._restore_plan(Path(artifact), self._snapshot_manifest(artifact))

    def plan_reinstall(self, name: str) -> tuple[ModulePackage, dict]:
        """The release and the inputs of an app that is not installed, from its safety point.

        The plan makes no new secrets.
        """
        manifest = self._snapshot_manifest(self.snapshot(name))
        if self.tools.release_resolver is None:
            raise BackupError("internal snapshot reinstall requires a Git release resolver")
        if self._installed_package(manifest["package_id"]) is not None:
            raise BackupError("The package is already installed. Restore its backup instead.")
        package = self._manifest_release(manifest)
        if package.kind != "app":
            raise BackupError("Install the Core in the setup first.")
        try:
            inputs = self._planned_inputs(package, manifest)
            load_secrets(self.data_dir, package.id, (spec.id for spec in package.secrets))
        except SecretsError as exc:
            raise BackupError(
                "The original secrets are missing in the project. Get them back from a matching project file; "
                "Studio does not generate new values here."
            ) from exc
        except (PackageError, LifecycleError, RunnerError) as exc:
            raise BackupError(str(exc)) from exc
        return package, inputs

    def _restore_plan(self, artifact: Path, manifest: dict) -> RestorePlan:
        if self.tools.release_resolver is None:
            raise BackupError("internal snapshot restore requires a Git release resolver")
        current = self._installed_package(manifest["package_id"])
        if current is None:
            raise BackupError(f"{manifest['package_id']} is not installed")
        package = self._manifest_release(manifest)
        paths = tuple(dict.fromkeys((*current.persistent_paths, *package.persistent_paths)))
        try:
            check_installed_paths(self.data_dir, load_state(self.data_dir), package.id, paths)
            inputs = self._planned_inputs(package, manifest)
            load_secrets(self.data_dir, package.id, (spec.id for item in (package, current) for spec in item.secrets))
        except (PackageError, LifecycleError, RunnerError, SecretsError) as exc:
            raise BackupError(str(exc)) from exc
        return RestorePlan(self._snapshot_info(artifact, manifest), package, current, inputs, paths)

    def _manifest_release(self, manifest: dict) -> ModulePackage:
        """The release that the manifest names. Raise `BackupError` if the manifest does not agree with it."""
        package = self.tools.release_resolver(
            manifest["package_id"], manifest["package_version"], manifest["release_tag"]
        )
        self._validate_manifest(manifest, package)
        return package

    def _planned_inputs(self, package: ModulePackage, manifest: dict) -> dict:
        """The inputs of the safety point for an apply of `package`.

        The plan of this apply raises an error if it is not possible.
        """
        inputs = resolve_inputs(package, manifest["inputs"], {})
        if package.kind == "app":
            ApplicationLifecycle(self.data_dir, self.target).plan(
                package, "apply", inputs=inputs, use_saved_inputs=False
            )
        plan_apply_state(self.data_dir, package, inputs)
        return inputs

    def create_module_backup(self, package: ModulePackage) -> Path:
        """Do the app export of the package (`backup.yml`). Then fetch its declared artifacts as one archive."""
        package = self._canonical(package)
        if not package.backup_artifact_paths or not self._has_playbook(package, "backup"):
            raise BackupError(f"package {package.id} does not implement an app export")
        if not self._operate(package, "backup", self._saved_inputs(package.id)):
            raise BackupError(f"The app export of {package.id} failed")
        destination_dir = self.module_dir / package.id
        destination_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        destination = destination_dir / f"{package.id}-{uuid.uuid4().hex}.tar.zst.age"
        with tempfile.TemporaryDirectory(prefix="vpsmith-module-backup-", dir=self.data_dir) as temporary:
            plain = Path(temporary) / "artifacts.tar.zst"
            self._run_automation(
                "fetch_artifacts.yml",
                {
                    "vpsmith_artifact_paths": list(package.backup_artifact_paths),
                    "vpsmith_archive_local": str(plain),
                },
            )
            staged = self._encrypt(plain, destination)
        self._publish_export(destination, staged)
        return destination

    def export_secrets(self, package: ModulePackage, *, replace: bool = False) -> SecretExportResult:
        """Recover the secrets of the package from the target. Merge only declared secrets that the project can keep.

        A stored secret stays if the target gives a different value for it. Only `replace` puts that value in its place.
        """
        package = self._canonical(package)
        if not self._has_playbook(package, "export-secrets"):
            raise BackupError(f"package {package.id} does not implement secrets recovery")
        raw = self._recovered_secrets(package)
        declared = {spec.id for spec in package.secrets}
        if not _is_secret_map(raw, declared):
            raise BackupError("package returned invalid or undeclared recovered secrets")
        kept = () if replace else self._stored_differently(package.id, raw)
        accepted = {key: value for key, value in raw.items() if key not in kept}
        merge_secret_values(self.data_dir, package.id, accepted, execute=self.tools.execute)
        return SecretExportResult(tuple(sorted(accepted)), tuple(sorted(declared - set(raw))), kept)

    def _stored_differently(self, package_id: str, recovered: dict[str, str]) -> tuple[str, ...]:
        """The recovered secrets for which the project has a different stored value."""
        stored = load_optional_secrets(self.data_dir, package_id, recovered, execute=self.tools.execute)
        return tuple(sorted(key for key, value in stored.items() if value != recovered[key]))

    def _recovered_secrets(self, package: ModulePackage) -> object:
        """Do the export of the secrets on the target. Give the JSON value that the export wrote."""
        with tempfile.TemporaryDirectory(prefix="vpsmith-secrets-export-", dir=self.data_dir) as temporary:
            local = Path(temporary) / "secrets.json"
            private_dir = f"/root/.vpsmith-export-{uuid.uuid4().hex}"
            remote = f"{private_dir}/secrets.json"
            self._run_automation("private_dir.yml", {"vpsmith_private_dir": private_dir})
            inputs = self._saved_inputs(package.id)
            inputs["vpsmith_export_secrets_remote"] = remote
            exported = self._operate(package, "export-secrets", inputs)
            # The fetch also removes the private folder, after an export with or without success.
            fetch = {"vpsmith_file_remote": remote, "vpsmith_file_local": str(local)}
            if not exported:
                try:
                    self._run_automation("fetch_file.yml", fetch)
                except BackupError:
                    pass
                raise BackupError(f"Could not recover the secrets of {package.id}")
            self._run_automation("fetch_file.yml", fetch)
            return self._read_json(local, "package returned invalid recovered secrets")

    def _run_automation(self, name: str, values: dict) -> None:
        context = PlaybookContext(self.data_dir, self.target, self.tools.output_callback, execute=self.tools.execute)
        try:
            run_automation(context, name, values)
        except AnsibleError as exc:
            raise BackupError(str(exc)) from exc

    def _operate(self, package: ModulePackage, operation: str, inputs: dict) -> bool:
        """Do the operation of the package on the target. Give `True` if it is a success."""
        context = OperationContext(self.data_dir, self.target, output_callback=self.tools.output_callback)
        result = self.tools.operation_runner(context, package, operation, inputs)
        return result.status == "success"

    def _note(self, text: str) -> None:
        if self.tools.output_callback is not None:
            self.tools.output_callback(text)

    def _canonical(self, package: ModulePackage) -> ModulePackage:
        """Give `package` if it is the release in the release cache of the project. Else raise `BackupError`."""
        expected = self.data_dir / "releases" / package.id / package.version
        if not _is_release_at(package, expected):
            raise BackupError("package is not a verified project release")
        try:
            canonical = load_package(expected)
        except (PackageError, OSError) as exc:
            raise BackupError("package release cache is invalid") from exc
        if canonical.id != package.id or canonical.version != package.version:
            raise BackupError("package release cache is invalid")
        return package

    def _saved_inputs(self, package_id: str) -> dict:
        try:
            state = load_state(self.data_dir)
        except StateError:
            return {}
        ref = _installed_ref(state, package_id)
        return {} if ref is None else ref.input_values

    def _installed_package(self, package_id: str) -> ModulePackage | None:
        ref = _installed_ref(load_state(self.data_dir), package_id)
        if ref is None:
            return None
        return self.tools.release_resolver(ref.id, ref.version, ref.release_tag)

    @staticmethod
    def _has_playbook(package: ModulePackage, operation: str) -> bool:
        return (package.path / "ansible" / f"{operation}.yml").is_file()


def _is_release_at(package: ModulePackage, expected: Path) -> bool:
    return package.path.resolve() == expected.resolve() and bool(package.release_tag) and bool(package.release_commit)


def _installed_ref(state: State, package_id: str) -> PackageRef | None:
    target = state.target
    if target is None:
        return None
    refs = (() if target.core is None else (target.core,)) + target.apps
    return next((ref for ref in refs if ref.id == package_id), None)


def _is_secret_map(raw: object, declared: set[str]) -> bool:
    """True if `raw` maps declared secrets to values that the project can keep."""
    return isinstance(raw, dict) and set(raw) <= declared and all(_is_secret_value(*item) for item in raw.items())


def _is_secret_value(key: object, value: object) -> bool:
    return isinstance(key, str) and isinstance(value, str) and value != "" and "\n" not in value and "\r" not in value
