"""The decrypted, open project (``<data>/open/<name>/``) as one object.

``Workspace`` reads and changes what is inside the open container: state, Git source and PAT,
release resolution, source and target setup, and backups. Every authority decision
(``release``) and every display-only lookup (``observe``) goes through it, so callers never
choose a release authority themselves. Opening and sealing the container is
``containers.ContainerStore``.
"""

import os
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path

from .ansible import AnsibleTarget, reset_known_host
from .backup import BackupPlaces, BackupTools
from .backup_manager import BackupManager
from .bootstrap import ensure_ssh_keypair, render_cloud_init
from .external import ExternalStore, StorageAccess, storage_accesses
from .files import write_durably
from .gitsync import (
    GitRepo,
    GitStatus,
    GitSyncError,
    changed_files,
    clone_repository,
    fetch_status,
    initialize_repository,
    tag_commits,
    verify_repository_access,
)
from .manifest import ModulePackage, PackageError, resolve_inputs, working_packages
from .model import GitSource, PackageRef, State, TargetState
from .overview import (
    OfferContext,
    PackageFacts,
    adopting,
    failed_install,
    install_offer,
    last_validation,
    package_step,
    previous_version,
    rebuild,
)
from .releases import (
    RELEASE_CATALOG,
    ReleaseRef,
    ReleaseSource,
    adopt_repository_releases,
    list_releases,
    materialize_release,
    release_catalog,
    release_tag,
)
from .secrets import (
    GITHUB_PAT_SECRET,
    ensure_local_age_identity,
    load_optional_secrets,
    load_secrets,
    merge_secret_values,
)
from .state import load_state, save_state

CLOUD_INIT_FILE = "cloud-init.user.yaml"
B2_EXPORT_FILE = "b2-exported-at"
DRAFT = "draft"  # stands for the version of the next release, before Studio makes it


class WorkspaceError(RuntimeError):
    """The open project lacks the configuration an action requires."""


@dataclass(frozen=True, slots=True)
class PackageStatus:
    """What a package page, its card and its overview row show, and the one next step they all lead to."""

    ref: PackageRef | None  # the installed reference
    releases: tuple  # (version, tag), oldest first
    changed: tuple | None  # working files that differ from the newest release, None if Studio cannot read the draft
    install: tuple | None  # the offered release (observed), its inputs and its kind (``overview.Offer``)
    installed: ModulePackage | None  # the installed release, observed
    previous: ModulePackage | None  # the release an update came from, offered as the way back (no persistent paths)
    export: ModulePackage | None  # the newest release, to recover secrets from an adopted VPS
    validation: dict | None  # the newest check of the installed package on the current target
    step: str  # overview.package_step
    failed_install: dict | None  # the last install on the current target, if it failed
    draft_inputs: dict | None  # the inputs for an install of the draft, or None if the target cannot take it now

    @property
    def rebuilding(self) -> bool:
        """The target is a new server that does not have the installed release yet (``overview.rebuild``)."""
        return self.install is not None and self.install[2] == "rebuild"


@dataclass(frozen=True, slots=True)
class StatusContext:
    """The values that each package status of one page reads."""

    git: GitStatus | None  # the local Git status, None if Studio could not read it
    history: list[dict]
    rebuilding: set[str]  # the installed packages that a new target did not apply again (``overview.rebuild``)


@dataclass(frozen=True, slots=True)
class GitHubAccess:
    """A private GitHub repository and the PAT for it."""

    username: str
    repository: str
    token: str = field(repr=False)

    def verify(self) -> None:
        verify_repository_access(self.username, self.repository, self.token)

    def clone(self, folder: Path) -> Path:
        """Clone the repository into the new folder ``repo`` in ``folder``."""
        return clone_repository(GitRepo(folder, self.token), self.username, self.repository)


class Workspace:
    def __init__(self, path: Path, backups: Path):
        self.path = Path(path)
        self.repo = self.path / "repo"
        self.backups_dir = Path(backups)

    # State --------------------------------------------------------------------------
    @cached_property
    def state(self) -> State:
        return load_state(self.path)

    def save(self, state: State) -> None:
        save_state(self.path, state)
        self.__dict__["state"] = state
        self.__dict__.pop("storage_accesses", None)

    def reload(self) -> State:
        self.__dict__.pop("state", None)
        return self.state

    def require_target(self) -> AnsibleTarget:
        return self.target

    @property
    def target(self) -> AnsibleTarget:
        target = self.state.target
        if target is None:
            raise WorkspaceError("No server is set up.")
        return AnsibleTarget(target.host, target.user, target.port)

    @property
    def installed(self) -> tuple[PackageRef, ...]:
        target = self.state.target
        if target is None:
            return ()
        return (() if target.core is None else (target.core,)) + target.apps

    def installed_ref(self, package_id: str) -> PackageRef | None:
        return next((ref for ref in self.installed if ref.id == package_id), None)

    # Git source ---------------------------------------------------------------------
    @property
    def remote(self) -> bool:
        return self.state.source is not None and self.state.source.kind == "github"

    @property
    def connected(self) -> bool:
        return self.state.source is not None and (self.repo / ".git").is_dir()

    @cached_property
    def token(self) -> str | None:
        """The GitHub PAT for remote projects; local Git never reads it."""
        self.require_repository()
        return load_secrets(self.path, None, (GITHUB_PAT_SECRET,))[GITHUB_PAT_SECRET] if self.remote else None

    def require_repository(self) -> Path:
        if not self.connected:
            raise WorkspaceError("No package source is set up.")
        return self.repo

    # Releases -----------------------------------------------------------------------
    def release(self, package_id: str, version: str, tag: str | None = None) -> ModulePackage:
        """An execution-grade release, freshly verified against its authority."""
        return self._materialize(package_id, version, tag, "github" if self.remote else "local")

    def observe(self, package_id: str, version: str, tag: str | None = None) -> ModulePackage:
        """A display-only release from local refs; never used to execute."""
        return self._materialize(package_id, version, tag, "observation")

    def installed_release(self, package_id: str) -> ModulePackage | None:
        """The installed release, executable but verified with local refs only (``known_release``)."""
        ref = self.installed_ref(package_id)
        return None if ref is None else self.known_release(ref.id, ref.version, ref.release_tag)

    def known_release(self, package_id: str, version: str, tag: str | None = None) -> ModulePackage:
        """A release that already ran here (installed, or kept in a safety point), verified with local refs only.

        Its tag must still resolve to the commit the release catalog bound, so operating what runs, re-applying
        it, restoring a safety point and rebuilding a lost VPS never wait for GitHub. Installing a version that
        is not installed keeps the fresh source check of ``release``.
        """
        return self._materialize(package_id, version, tag, "local")

    def releases(self, package_id: str, *, observed: bool = True) -> tuple[tuple[str, str], ...]:
        source = ReleaseSource(GitRepo(self.require_repository(), self.token), self.remote)
        return list_releases(source, package_id, observed=observed)

    def status_context(self, git: GitStatus | None, history: list[dict]) -> StatusContext:
        """The `StatusContext` for `package_status`, one for each page."""
        return StatusContext(git, history, {item.id for item in rebuild(self.state, history).apply})

    def package_status(
        self, package: ModulePackage, context: StatusContext, chosen: str | None = None
    ) -> PackageStatus:
        """The one status that a package page, its card and its overview row show. It reads only local refs.

        ``package`` is the draft, or the installed release if Studio cannot read the draft. ``chosen`` is the version
        that an adoption starts from (``overview.install_offer``).
        """
        ref, git = self.installed_ref(package.id), context.git
        try:
            releases = () if git is None else self.releases(package.id)
        except GitSyncError:
            git, releases = None, ()
        changed = None if package.release_commit else self._changed(package.id, releases)
        failed = False
        try:
            install, hint = self._offer(package, releases, context, chosen)
        except (PackageError, GitSyncError):
            install, hint, failed = None, None, True
        try:
            installed, export = self._runtime(package, ref, releases, context)
        except (PackageError, GitSyncError):
            installed, export, failed = None, None, True
        previous = self._previous(package, ref, installed, context)
        validation = last_validation(context.history, package.id) if ref else None
        facts = PackageFacts(
            installed=ref is not None,
            release_error=failed,
            recover_secrets=export is not None,
            working_ahead=_working_ahead(changed, git),
            git_error=git is None,
            check_failed=validation is not None and validation.get("status") == "failed",
        )
        step = package_step(install, hint, facts)
        draft = self._draft_inputs(package, releases, context) if step == "release" else None
        failed_run = failed_install(context.history, package.id)
        return PackageStatus(
            ref, releases, changed, install, installed, previous, export, validation, step, failed_run, draft
        )

    def _changed(self, package_id: str, releases: tuple) -> tuple:
        """The files of the draft that differ from the newest release."""
        base_ref = releases[-1][1] if releases else ""
        return changed_files(GitRepo(self.repo, self.token), f"packages/{package_id}", base_ref=base_ref)

    def _draft_inputs(self, package: ModulePackage, releases: tuple, context: StatusContext) -> dict | None:
        """The inputs for an install of the draft as the next release, or None if the target cannot take it now."""
        if self._recovers_secrets(package, context):  # with the first release of the package
            return None
        offer, _hint = install_offer(self.state, package, (*releases, (DRAFT, None)), OfferContext(context.rebuilding))
        return offer.inputs if offer is not None and offer.version == DRAFT else None

    def _offer(self, package: ModulePackage, releases: tuple, context: StatusContext, chosen: str | None) -> tuple:
        """``(install, hint)``: the offered release with its inputs and its kind, or None and the cause."""
        offer, hint = install_offer(self.state, package, releases, OfferContext(context.rebuilding, chosen))
        if offer is None:
            return None, hint
        return (self.observe(package.id, offer.version, offer.tag), offer.inputs, offer.kind), hint

    def _runtime(
        self, package: ModulePackage, ref: PackageRef | None, releases: tuple, context: StatusContext
    ) -> tuple:
        """``(installed, export)``: the installed release, or else the newest release if it first recovers secrets."""
        if ref is not None:
            return self.observe(package.id, ref.version, ref.release_tag), None
        if releases and self._recovers_secrets(package, context):
            return None, self.observe(package.id, *releases[-1])
        return None, None

    def _recovers_secrets(self, package: ModulePackage, context: StatusContext) -> bool:
        """On an adopted VPS, Studio gets the secrets of a package back before it applies the package."""
        playbook = package.path / "ansible" / "export-secrets.yml"
        waits = adopting(self.state, package.id) and not _secrets_recovered(context.history, package.id)
        return waits and playbook.is_file()

    def _previous(
        self, package: ModulePackage, ref: PackageRef | None, installed: ModulePackage | None, context: StatusContext
    ) -> ModulePackage | None:
        """The release that the update replaced, as the way back. The two releases must keep no data."""
        if installed is None or installed.persistent_paths:
            return None
        if package.id in context.rebuilding:
            return None
        version = previous_version(context.history, package.id, ref.version)
        if not version:
            return None
        try:
            candidate = self.observe(package.id, version)
        except (PackageError, GitSyncError):
            return None
        return None if candidate.persistent_paths else candidate

    def latest_releases(self) -> dict[str, ModulePackage]:
        """The newest observed release per working package (dashboard, setup checklist)."""
        latest = {}
        for working in working_packages(self.require_repository()):
            releases = self.releases(working.id)
            if releases:
                try:
                    latest[working.id] = self.observe(working.id, *releases[-1])
                except (PackageError, GitSyncError):
                    continue
        return latest

    def _materialize(self, package_id, version, tag, authority) -> ModulePackage:
        return materialize_release(
            self.path,
            GitRepo(self.require_repository(), self.token),
            ReleaseRef(package_id, version, tag or release_tag(package_id, version)),
            authority=authority,
        )

    # Source selection (exactly once at onboarding; GitHub may be reconnected) -------------
    def use_local_git(self) -> None:
        self._require_unconnected()
        initialize_repository(self.path)
        self.save(replace(self.state, source=GitSource(kind="local")))

    def connect_github(self, access: GitHubAccess) -> None:
        self._require_unconnected()
        ensure_local_age_identity(self.path)
        try:
            access.verify()
            self._adopt_clone(access.clone(self.path), access)
        except Exception:
            shutil.rmtree(self.repo, ignore_errors=True)
            (self.path / RELEASE_CATALOG).unlink(missing_ok=True)
            raise
        self._set_github(access)

    def reconnect_github(self, access: GitHubAccess) -> None:
        """Swap in another clone only if it still carries every installed release unchanged."""
        if not self.remote:
            raise WorkspaceError("This project does not use GitHub.")
        access.verify()
        with tempfile.TemporaryDirectory(prefix="vpsmith-reconnect-", dir=self.path) as temporary:
            staged = access.clone(Path(temporary))
            trusted, offered = release_catalog(self.repo), tag_commits(GitRepo(staged, access.token), "vpsmith/")
            missing = next(
                (
                    ref.release_tag
                    for ref in self.installed
                    if offered.get(ref.release_tag) is None or offered[ref.release_tag] != trusted.get(ref.release_tag)
                ),
                None,
            )
            if missing is not None:
                raise WorkspaceError(f"The new repository lacks the installed version {missing}.")
            previous = self.path / ".repo-previous"
            shutil.rmtree(previous, ignore_errors=True)
            self.repo.replace(previous)
            staged.replace(self.repo)
            shutil.rmtree(previous)
        self._adopt_clone(self.repo, access)
        self._set_github(access)

    def replace_token(self, token: str) -> None:
        if not self.remote:
            raise WorkspaceError("This project does not use GitHub.")
        source = self.state.source
        verify_repository_access(source.username, source.repository, token)
        fetch_status(GitRepo(self.require_repository(), token))
        merge_secret_values(self.path, None, {GITHUB_PAT_SECRET: token})
        self.__dict__["token"] = token

    # Target setup (undoable until the first bootstrap; afterwards `retarget` points at a new server) --
    def configure_cloud_init(self, core: ModulePackage, connection: AnsibleTarget, inputs: dict) -> str:
        """Bind the target to a Core release and render the Cloud-init the admin gives the provider."""
        self._require_untargeted()
        if core.kind != "core":
            raise WorkspaceError("cloud-init requires a Core package")
        inputs = resolve_inputs(core, inputs, {})
        _private_key, public_key = ensure_ssh_keypair(self.path)
        ensure_local_age_identity(self.path)
        rendered = render_cloud_init(core, ssh_public_key=public_key.read_text(encoding="utf-8").strip(), values=inputs)
        desired = PackageRef.with_inputs(core.id, core.version, core.release_tag, inputs)
        self.save(
            replace(
                self.state, target=TargetState(connection.host, connection.user, connection.port, desired_core=desired)
            )
        )
        (self.path / CLOUD_INIT_FILE).write_text(rendered, encoding="utf-8")
        return rendered

    def adopt_target(self, connection: AnsibleTarget) -> None:
        """Connect an existing VPS; the first Core apply then adopts it from a release."""
        self._require_untargeted()
        ensure_local_age_identity(self.path)
        ensure_ssh_keypair(self.path)
        self.save(replace(self.state, target=TargetState(connection.host, connection.user, connection.port)))

    def discard_target(self) -> TargetState:
        """Undo the choice of Cloud-init or existing VPS before the first bootstrap, while nothing is installed.

        The key pair, the repository and the known host keys stay; Studio contacts no server.
        """
        target = self.state.target
        if not _discardable(target):
            raise WorkspaceError(
                "You can only discard a server before its first connection check and without an installation."
            )
        self.save(replace(self.state, target=None))
        (self.path / CLOUD_INIT_FILE).unlink(missing_ok=True)
        return target

    def retarget(self, connection: AnsibleTarget, *, same_server: bool = False) -> None:
        """Correct host, port or user before the first bootstrap, or afterwards set a new server.

        A new server (a rebuild or a move) keeps packages, inputs, secrets, SSH key and repository.
        Studio forgets the host keys of both addresses and renders Cloud-init from the installed Core;
        then the bootstrap gate and the installed releases follow again (``overview.rebuild``).
        Before the first bootstrap, Cloud-init depends only on the Core inputs and the key, so it stays.
        ``same_server`` only replaces the connection and keeps everything else, the bootstrap included;
        ``workflows.move_connection`` first checks that the new connection reaches a known host key.
        """
        target = self.state.target
        if target is None:
            raise WorkspaceError("No server is set up.")
        if target.bootstrap_complete and not same_server:
            for host in (self.target, connection):
                reset_known_host(self.path, host)
            core = target.core or target.desired_core
            if core is not None:
                _private_key, public_key = ensure_ssh_keypair(self.path)
                rendered = self._cloud_init(core, public_key.read_text(encoding="utf-8").strip())
                (self.path / CLOUD_INIT_FILE).write_text(rendered, encoding="utf-8")
        connected = replace(target, host=connection.host, user=connection.user, port=connection.port)
        self.save(
            replace(self.state, target=connected if same_server else replace(connected, bootstrap_complete=False))
        )

    def replace_ssh_key(self, private_key: Path, public_key: Path) -> None:
        """Switch to a new key pair; the Cloud-init for a later new server then authorizes its public key."""
        target = self.state.target
        core = None if target is None else target.core or target.desired_core
        rendered = None if core is None else self._cloud_init(core, public_key.read_text(encoding="utf-8").strip())
        ssh = self.path / "ssh"
        os.replace(private_key, ssh / "id_ed25519")
        os.replace(public_key, ssh / "id_ed25519.pub")
        if rendered is not None:
            (self.path / CLOUD_INIT_FILE).write_text(rendered, encoding="utf-8")

    def _cloud_init(self, core: PackageRef, public_key: str) -> str:
        """Cloud-init from the target's Core release, checked locally against the catalog."""
        release = self._materialize(core.id, core.version, core.release_tag, "local")
        return render_cloud_init(release, ssh_public_key=public_key, values=core.input_values)

    @property
    def cloud_init(self) -> str | None:
        path = self.path / CLOUD_INIT_FILE
        return path.read_text(encoding="utf-8") if path.is_file() else None

    @property
    def last_b2_export(self) -> str | None:
        path = self.path / B2_EXPORT_FILE
        return path.read_text(encoding="utf-8").strip() if path.is_file() else None

    def record_b2_export(self) -> None:
        """Kept outside the state: exporting must not invalidate signed plans bound to it."""
        write_durably(self.path / B2_EXPORT_FILE, datetime.now(UTC).isoformat(timespec="seconds").encode())

    def restore_b2_export(self, previous: str | None) -> None:
        """Undo ``record_b2_export`` after a failed export."""
        if previous is None:
            (self.path / B2_EXPORT_FILE).unlink(missing_ok=True)
        else:
            write_durably(self.path / B2_EXPORT_FILE, previous.encode())

    @property
    def public_key(self) -> str | None:
        """Read-only: the key pair is created by target setup, never by viewing it."""
        path = self.path / "ssh" / "id_ed25519.pub"
        return path.read_text(encoding="utf-8").strip() if path.is_file() else None

    def _require_untargeted(self) -> None:
        if self.state.target is not None:
            raise WorkspaceError("The server is already saved.")

    def _require_unconnected(self) -> None:
        if self.state.source is not None:
            raise WorkspaceError("The package source is already chosen.")

    def _adopt_clone(self, repo: Path, access: GitHubAccess) -> None:
        """Accept the release tags of the new clone and keep its PAT."""
        adopt_repository_releases(repo, access.token, replace_all=True)
        merge_secret_values(self.path, None, {GITHUB_PAT_SECRET: access.token})

    def _set_github(self, access: GitHubAccess) -> None:
        source = GitSource(kind="github", username=access.username, repository=access.repository)
        self.save(replace(self.state, source=source))
        self.__dict__["token"] = access.token

    # Backups ------------------------------------------------------------------------
    @cached_property
    def storage_accesses(self) -> dict[str, StorageAccess]:
        return storage_accesses(self.path, self.state.project_name, self.state.storage)

    def backups(self, emit=None, *, with_target: bool = True):
        """Safety points and app exports; restore verifies its releases against the catalog (``known_release``)."""
        return BackupManager(
            self.path,
            self.target if with_target else None,
            backups=self.backups_dir,
            tools=BackupTools(
                release_resolver=self.known_release,
                output_callback=emit,
                places=BackupPlaces(
                    self.state.storage,
                    {storage_id: ExternalStore(access) for storage_id, access in self.storage_accesses.items()},
                ),
            ),
        )

    # Secrets ------------------------------------------------------------------------
    def stored_secrets(self, *packages: ModulePackage) -> dict[str, str]:
        """The stored values of the secrets that these releases of one package declare."""
        ids = [spec.id for package in packages for spec in package.secrets]
        return load_optional_secrets(self.path, packages[0].id, ids) if ids else {}


def _working_ahead(changed: tuple | None, git: GitStatus | None) -> bool:
    """The files of the package are different from the newest release, and the `GitStatus` is `in_sync`."""
    return bool(changed) and git is not None and git.in_sync


def _secrets_recovered(history: list[dict], package_id: str) -> bool:
    """The history has a successful secret export of the package."""
    export = ("export-secrets", package_id, "success")
    return any((entry.get("operation"), entry.get("package_id"), entry.get("status")) == export for entry in history)


def _discardable(target: TargetState | None) -> bool:
    """A target before the first bootstrap without an installation."""
    return target is not None and not target.bootstrap_complete and target.core is None and not target.apps
