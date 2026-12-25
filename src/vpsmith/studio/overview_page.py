"""The parts of the overview page (`/target`): the package rows, the card "Nächste Aktion" and the reminders."""

from vpsmith.platform.bootstrap import BOOTSTRAP_HINTS
from vpsmith.platform.gitsync import GitRepo, GitStatus, GitSyncError, local_status
from vpsmith.platform.manifest import PackageError, working_packages
from vpsmith.platform.model import PackageRef, TargetState
from vpsmith.platform.overview import (
    GitSummary,
    OverviewFacts,
    days_since,
    next_action,
    package_health,
    rebuild,
    stale_snapshots,
    summarize_git,
)
from vpsmith.platform.workspace import Workspace

from .common import next_action_view

B2_REMINDER_DAYS = 30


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


def package_steps(ws: Workspace, status: GitStatus | None, history: list[dict]) -> dict:
    """The step of the row of each installed package: the step that its package page shows."""
    context = ws.status_context(status, history)
    working = {package.id: package for package in working_packages(ws.repo)}
    return {ref.id: ws.package_status(working[ref.id], context) for ref in ws.installed if ref.id in working}


def has_released_core(latest: dict) -> bool:
    return any(package.kind == "core" for package in latest.values())


def next_action_card(facts: OverviewFacts) -> tuple:
    """The health of the packages, and the card "Nächste Aktion". The GitHub status refresh shows the card too."""
    action = next_action(facts)
    health = package_health(facts.state, facts.history, facts.latest_releases)
    return health, {
        "action": None if action.kind == "all_clear" else next_action_view(action),
        "clear_age": max((item.validation_age_days or 0 for item in health), default=None),
    }


def bootstrap_diagnosis(target: TargetState | None, attempts: list[dict]) -> dict | None:
    """The cause of the last bootstrap check if it did not succeed, while the target waits for its bootstrap."""
    if target is None or target.bootstrap_complete:
        return None
    last = attempts[-1] if attempts else {}
    if last.get("status") != "failed":
        return None
    return {"title": str(last.get("error") or BOOTSTRAP_HINTS["unknown"]), "log": last.get("operation_id")}


def b2_reminder(ws: Workspace) -> str | None:
    """A reminder to export the project file, when the target has a Core.

    The project file has the key to each safety point. With Local Git, it also has the only copy of the repository.
    """
    target = ws.state.target
    if target is None or target.core is None:
        return None
    holds = "den Schlüssel zu allen Sicherheitspunkten" + (
        "" if ws.remote else " und die einzige Kopie von Repo, Historie und Freigaben"
    )
    age = days_since(ws.last_b2_export)
    if age is None:
        return f"Noch keine Projektdatei exportiert. Sie enthält {holds}."
    if age > B2_REMINDER_DAYS:
        return f"Letzter Export der Projektdatei vor {age} Tagen. Sie enthält {holds}."
    return None


def snapshot_reminder(ws: Workspace, history: list[dict], snapshots: list) -> tuple:
    """The packages with persistent data that have no safety point, or only a safety point that is too early.

    During a rebuild, there is no reminder.
    """
    if not _core_on_target(ws.state.target) or rebuild(ws.state, history, snapshots):
        return ()
    return stale_snapshots([ref.id for ref in ws.installed if _keeps_data(ws, ref)], snapshots)


def _core_on_target(target: TargetState | None) -> bool:
    return target is not None and target.core is not None and target.bootstrap_complete


def _keeps_data(ws: Workspace, ref: PackageRef) -> bool:
    try:
        return bool(ws.observe(ref.id, ref.version, ref.release_tag).persistent_paths)
    except (PackageError, GitSyncError):
        return False
