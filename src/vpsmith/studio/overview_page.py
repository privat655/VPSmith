"""The parts of the overview page (`/target`): the packages, the next action and the reminders."""

from dataclasses import dataclass

from vpsmith.platform.backup import SnapshotEntry
from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS
from vpsmith.platform.gitsync import GitRepo, GitStatus, GitSyncError, local_status
from vpsmith.platform.history import read_history
from vpsmith.platform.manifest import PackageError, scan_packages, working_packages
from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.overview import (
    GitSummary,
    OverviewFacts,
    days_since,
    next_action,
    rebuild,
    stale_snapshots,
    summarize_git,
)
from vpsmith.platform.project_copies import read_copies
from vpsmith.platform.workspace import PackageStatus, Workspace

from .i18n import _, plural, when
from .rail import package_problem, package_rail
from .texts import next_action_view

EXPORT_REMINDER_DAYS = 30


@dataclass(frozen=True)
class PackageRow:
    """A package on the overview and on the packages page.

    Its `status` is None if Studio can read neither the draft nor the installed release.
    """

    id: str
    name: str
    kind: str | None
    ref: PackageRef | None
    status: PackageStatus | None

    @property
    def rail(self) -> tuple:
        return package_rail(self.ref, self.status)

    @property
    def problem(self) -> dict | None:
        return package_problem(self.status) if self.status else None

    @property
    def url(self) -> str | None:
        return app_url(self.ref, self.kind)


def app_url(ref: PackageRef | None, kind: str | None) -> str | None:
    """The address of an installed app: packages name its host name in the input `hostname`.

    The `hostname` of a Core is the name of the server, not a page.
    """
    host = ref.input_values.get("hostname") if ref and kind != "core" else None
    return f"https://{host}" if isinstance(host, str) and host else None


def package_rows(ws: Workspace, git: GitStatus | None, history: list[dict]) -> list[PackageRow]:
    """The packages in the repository, then the installed packages that Studio cannot read there."""
    valid, _invalid = scan_packages(ws.repo / "packages")
    present = {package.id for package in valid}
    context = ws.status_context(git, history)
    packages = [*valid, *(_installed_package(ws, ref) for ref in ws.installed if ref.id not in present)]
    return [
        PackageRow(item.id, item.id, None, item, None)
        if isinstance(item, PackageRef)
        else PackageRow(
            item.id, item.display_name, item.kind, ws.installed_ref(item.id), ws.package_status(item, context)
        )
        for item in packages
    ]


def _installed_package(ws: Workspace, ref: PackageRef):
    """The installed release, or its reference if Studio cannot read the release."""
    try:
        return ws.observe(ref.id, ref.version, ref.release_tag)
    except (PackageError, GitSyncError):
        return ref


def latest_releases(ws: Workspace) -> dict:
    try:
        return ws.latest_releases()
    except GitSyncError:
        return {}


def git_status(ws: Workspace) -> tuple[GitStatus | None, GitSummary]:
    try:
        status = local_status(GitRepo(ws.repo, ws.token), remote=ws.remote)
    except GitSyncError:
        return None, GitSummary("unreachable")
    return status, summarize_git(status, None)


def has_released_core(latest: dict) -> bool:
    return any(package.kind == "core" for package in latest.values())


def overview_values(ws: Workspace, git: GitSummary | None = None) -> dict:
    """The packages and the next action. The GitHub status refresh gives its fresh `git` state."""
    history, rows, latest = read_history(ws.path), [], {}
    if ws.connected:
        latest = latest_releases(ws)
        status, local = git_status(ws)
        rows, git = package_rows(ws, status, history), git or local
    snapshots = ws.backups(with_target=False).snapshots()
    facts = OverviewFacts(
        ws.state, git or GitSummary("unconnected"), history, latest, has_released_core(latest), snapshots, *_open(rows)
    )
    action, names = next_action(facts), {row.id: row.name for row in rows}
    package_id = action.package_id or action.failed_package_id
    return {
        "rows": rows,
        # The notice of a check that is due has the same button.
        "check_all": _checkable(ws.state, history) and action.kind != "stale_validation",
        "action": next_action_view(action, names.get(package_id, package_id or "")),
        "main_package": package_id,
        "health": _health(ws.state.target, rows),
        "snapshot_reminder": _snapshot_reminder(ws, history, snapshots, names),
    }


def _open(rows: list[PackageRow]) -> tuple[tuple, tuple]:
    """The packages that wait for an install, and the packages whose last install failed."""
    known = [row for row in rows if row.status]
    # The target can take the draft or a release of the package now.
    waiting = tuple(row.id for row in known if row.status.step == "apply" or row.status.draft_inputs is not None)
    return waiting, tuple(row.id for row in known if row.status.failed_install)


def _health(target: TargetState | None, rows: list[PackageRow]) -> tuple[str, str]:
    """One sentence about the target, and its tone. Studio knows only its own checks: it does not watch the target."""
    if target is None:
        return "open", _("Noch kein Server eingerichtet")
    if not target.bootstrap_complete:
        return "open", _("Noch nicht verbunden")
    failed = [row.name for row in rows if row.problem]
    if failed:
        return "bad", _("Bitte ansehen: {packages}", packages=", ".join(failed))
    return _checks([row.status and row.status.validation for row in rows if row.ref])


def _checks(checks: list[dict | None]) -> tuple[str, str]:
    """The sentence about the last checks of the installed packages. None stands for a package without a check."""
    if not checks:
        return "open", _("Verbunden, noch nichts installiert")
    if None in checks:
        return "open", _("Noch nicht alles geprüft")
    newest = max(check.get("finished_at") or "" for check in checks)
    return "ok", _("Alle Prüfungen bestanden, zuletzt {time}", time=when(newest))


def bootstrap_problem(target: TargetState | None, history: list[dict]) -> dict | None:
    """The cause of the last connection check if it did not succeed, while the target waits for its first one."""
    if target is None or target.bootstrap_complete:
        return None
    last = next((entry for entry in reversed(history) if entry.get("operation") == "bootstrap"), {})
    if last.get("status") != "failed":
        return None
    return {"cause": str(last.get("error") or BOOTSTRAP_HINTS["unknown"]), "log": last.get("operation_id")}


def export_reminder(ws: Workspace) -> str | None:
    """A reminder to export the project file, when the target has a Core.

    The project file has the key to each safety point. With Local Git, it also has the only copy of the repository.
    """
    target = ws.state.target
    if target is None or target.core is None:
        return None
    if _has_copy(ws):
        return None
    age = days_since(ws.last_b2_export)
    if age is None:
        return _("Die Projektdatei wurde noch nie exportiert.")
    if age > EXPORT_REMINDER_DAYS:
        return _("Die Projektdatei wurde zuletzt vor {count} Tagen exportiert.", count=age)
    return None


def _has_copy(ws: Workspace) -> bool:
    """An external storage has the newest project file, or a recent one if the last attempt failed."""
    copies, settings = read_copies(ws.backups_dir), ws.state.storage
    selected = [copies.get(storage, {}) for storage in settings.project_file]
    return any(
        copy.get("at") and (not copy.get("error") or days_since(copy["at"]) <= EXPORT_REMINDER_DAYS)
        for copy in selected
    )


def _snapshot_reminder(ws: Workspace, history: list[dict], snapshots: list, names: dict) -> str | None:
    """The packages with persistent data that have no safety point, or only a safety point that is too early.

    During a rebuild, there is no reminder.
    """
    if not _core_on_target(ws.state.target) or rebuild(ws.state, history, snapshots):
        return None
    stale = stale_snapshots([ref.id for ref in ws.installed if _keeps_data(ws, ref)], snapshots)
    if not stale:
        return None
    packages = ", ".join(names.get(package_id, package_id) for package_id, _age in stale)
    return plural(
        len(stale),
        "{packages} braucht eine neue Sicherung.",
        "{packages} brauchen eine neue Sicherung.",
        packages=packages,
    )


def snapshot_groups(ws: Workspace, entries: list[SnapshotEntry]) -> list[dict]:
    """The safety points of each package: first the installed packages, then the packages that only have some."""
    installed = [ref.id for ref in ws.installed]
    others = [entry.info.package_id for entry in entries if entry.info.package_id not in installed]
    names = {package.id: package.display_name for package in working_packages(ws.repo)} if ws.connected else {}
    return [
        {
            "id": package_id,
            "name": names.get(package_id, package_id),
            "installed": package_id in installed,
            "snapshots": [entry for entry in entries if entry.info.package_id == package_id],
        }
        for package_id in dict.fromkeys((*installed, *others))
    ]


def _checkable(state: State, history: list[dict]) -> bool:
    """The target has a Core, and all the installed packages are on it. After a move, it does not have them yet."""
    return _core_on_target(state.target) and not rebuild(state, history).apply


def _core_on_target(target: TargetState | None) -> bool:
    return target is not None and target.core is not None and target.bootstrap_complete


def _keeps_data(ws: Workspace, ref: PackageRef) -> bool:
    try:
        return bool(ws.observe(ref.id, ref.version, ref.release_tag).persistent_paths)
    except (PackageError, GitSyncError):
        return False
