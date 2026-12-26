"""Presentation-neutral summaries derived from project state."""

from dataclasses import dataclass
from datetime import UTC, datetime

from .model import State
from .releases import version_key

STALE_VALIDATION_DAYS = 14
SNAPSHOT_REMINDER_DAYS = 7


@dataclass(frozen=True, slots=True)
class GitSummary:
    kind: str  # unconnected, clean, ahead, behind, diverged, dirty, unreachable
    ahead: int = 0
    behind: int = 0


@dataclass(frozen=True, slots=True)
class PackageHealth:
    package_id: str
    version: str
    latest_version: str | None
    validation_status: str | None
    validation_finished_at: str | None

    @property
    def validation_age_days(self):
        return days_since(self.validation_finished_at)

    @property
    def validation_failed(self):
        return self.validation_status == "failed"

    @property
    def validation_due(self):
        return self.validation_status is None or _overdue(self.validation_age_days, STALE_VALIDATION_DAYS)

    @property
    def update_available(self):
        return self.latest_version is not None and self.latest_version != self.version


@dataclass(frozen=True, slots=True)
class NextAction:
    kind: str  # connect_source, adopt_core_release, configure_target, git_unreachable, git_diverged, bootstrap,
    # adopt_core, apply_core, rebuild_apply, rebuild_first_app, rebuild_restore, install_failed, validation_failed,
    # update, waiting, stale_validation, all_clear
    package_id: str | None = None
    version: str | None = None
    failed_package_id: str | None = None
    created_at: str | None = None  # the safety point a rebuild restores: its time
    snapshot: str | None = None  # and its archive name


@dataclass(frozen=True, slots=True)
class OverviewFacts:
    """The values that select the next step of the overview (``next_action``)."""

    state: State
    git: GitSummary
    history: list[dict]
    latest_releases: dict  # the newest release of each package
    has_released_core: bool
    snapshots: tuple | list = ()  # the safety points, newest first (``BackupManager.snapshots``)
    waiting: tuple = ()  # the packages with a draft or a release that is not on the target yet
    failed_installs: tuple = ()  # the packages whose last install failed (``failed_install``)

    @property
    def target(self):
        return self.state.target


@dataclass(frozen=True, slots=True)
class Offer:
    """The apply a package page offers: a release (by version, and tag when known), its inputs and its kind."""

    version: str
    tag: str | None
    inputs: dict
    kind: str  # install, update, adopt (the core of an adopted VPS) or rebuild (the installed release on a new target)


@dataclass(frozen=True, slots=True)
class OfferContext:
    """The values of a page that change an offer (``install_offer``)."""

    rebuilding: set | frozenset = frozenset()  # the installed packages that a new target did not apply again
    chosen: str | None = None  # the version that an adoption starts from


_NO_CONTEXT = OfferContext()


@dataclass(frozen=True, slots=True)
class PackageFacts:
    """The facts of a package page that can select its next step (``package_step``)."""

    installed: bool
    release_error: bool
    recover_secrets: bool
    working_ahead: bool
    git_error: bool
    check_failed: bool


@dataclass(frozen=True, slots=True)
class Rollback:
    """The way back a plan names (``rollback``), and the version it leads to when it has one."""

    kind: str  # fix_core, remove_app, previous_values, update_again, back, restore_snapshot, reinstall(_restore)
    version: str | None = None


@dataclass(frozen=True, slots=True)
class Rebuild:
    """What a target set anew still lacks: the installed releases, then the data of an earlier target."""

    apply: tuple = ()  # installed package references the current target has not applied, Core first
    restore: tuple = ()  # per applied package, the safety point of its last data when it predates the current target

    def __bool__(self):
        return bool(self.apply or self.restore)


def setup_steps(state: State, has_released_core: bool) -> tuple[tuple[str, str], ...]:
    """The steps of the setup in order, each as (name, "done", "active" or "open"). Empty when all steps are done."""
    target = state.target
    core_installed = target is not None and target.core is not None
    steps = (
        ("source", state.source is not None),
        ("core", has_released_core or core_installed),
        ("server", target is not None),
        ("connect", _bootstrapped(target)),
        ("install", core_installed),
    )
    active = next((name for name, done in steps if not done), None)
    if active is None:
        return ()
    return tuple((name, "done" if done else "active" if name == active else "open") for name, done in steps)


def summarize_git(status, error):
    if error is not None:
        return GitSummary("unreachable")
    if status.ahead and status.behind:
        return GitSummary("diverged", status.ahead, status.behind)
    if status.dirty:
        return GitSummary("dirty", status.ahead, status.behind)
    if status.ahead:
        return GitSummary("ahead", status.ahead, status.behind)
    if status.behind:
        return GitSummary("behind", status.ahead, status.behind)
    return GitSummary("clean")


def _moment(timestamp):
    if not timestamp:
        return None
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def days_since(timestamp):
    moment = _moment(timestamp)
    return None if moment is None else max(0, (datetime.now(UTC) - moment).days)


def _overdue(days, limit):
    """An unknown age (None) is not overdue."""
    return (days or 0) > limit


def _succeeded(entry, operation):
    return entry.get("operation") == operation and entry.get("status") == "success"


def _target_start(history):
    """The index of the last successful bootstrap check: setting a new target makes the next one count."""
    for index in range(len(history) - 1, -1, -1):
        if _succeeded(history[index], "bootstrap"):
            return index
    return None


def current_target(history):
    """The operations on the current target; without a recorded bootstrap, all of them."""
    start = _target_start(history)
    return history if start is None else history[start + 1 :]


def _bootstrapped(target):
    return target is not None and target.bootstrap_complete


def _installed(target):
    return (() if target.core is None else (target.core,)) + target.apps


def _installed_ref(target, package_id):
    return next((ref for ref in _installed(target) if ref.id == package_id), None)


def rebuild(state, history, snapshots=()):
    """After the change to a new server and its bootstrap: the steps that bring the installed state back.

    ``snapshots`` are the project's safety points, newest first (``BackupManager.snapshots``).
    """
    target, start = state.target, _target_start(history)
    if not _bootstrapped(target) or start is None:
        return Rebuild()
    since = _moment(history[start].get("finished_at"))
    applied = {entry.get("package_id") for entry in history[start + 1 :] if _succeeded(entry, "apply")}
    refs = _installed(target)
    restore = (_data_to_restore(snapshots, ref.id, since) for ref in refs if ref.id in applied)
    return Rebuild(tuple(ref for ref in refs if ref.id not in applied), tuple(point for point in restore if point))


def _on_target(timestamp, since):
    """True if ``timestamp`` is not before the bootstrap check at ``since`` that started the current target.

    Safety points record whole seconds. If ``since`` is None (no time of the bootstrap check), the result is True
    for each ``timestamp``, also for None.
    """
    moment = _moment(timestamp)
    return since is None or (moment is not None and moment >= since.replace(microsecond=0))


def _data_to_restore(snapshots, package_id, since):
    """The safety point with the last data of the package, if the current target did not make it and did not
    restore the package.
    """
    own = list(_snapshots_of(snapshots, package_id))
    last = last_data(own)
    if not last or not last.info.persistent_paths:
        return None
    if _on_target(last.info.created_at, since):
        return None
    restored = any(_on_target(entry.restored_at, since) for entry in own if entry.restored_at)
    return None if restored else last


def _snapshots_of(snapshots, package_id):
    return (entry for entry in snapshots if entry.info and entry.info.package_id == package_id)


def last_data(entries):
    """The safety point holding a package's last data: the newest, unless an older one was restored after it.

    A restore first saves the state it replaces as a new safety point, and that state must not come back on a
    new server. The restore finishes after taking it, so within the same second the restored one is later.
    """
    floor = datetime.min.replace(tzinfo=UTC)
    return max(
        entries,
        key=lambda entry: max((_moment(entry.info.created_at) or floor, 0), (_moment(entry.restored_at) or floor, 1)),
        default=None,
    )


def stale_snapshots(package_ids, snapshots):
    """(package id, age in days or None) for each package whose newest safety point is missing or old."""
    stale = []
    for package_id in package_ids:
        newest = next(_snapshots_of(snapshots, package_id), None)
        age = newest and days_since(newest.info.created_at)
        if newest is None or _overdue(age, SNAPSHOT_REMINDER_DAYS):
            stale.append((package_id, age))
    return tuple(stale)


def last_validation(history, package_id=None):
    """The newest validation on the current target: one of a replaced server says nothing."""
    for entry in reversed(current_target(history)):
        if entry.get("operation") == "validate" and package_id in (None, entry.get("package_id")):
            return entry
    return None


def failed_install(history, package_id):
    """The entry of the last install of the package on the current target, if it failed. A remove clears it."""
    for entry in reversed(current_target(history)):
        if entry.get("package_id") != package_id:
            continue
        if entry.get("operation") == "apply":
            return entry if entry.get("status") == "failed" else None
        if _succeeded(entry, "remove"):
            return None
    return None


def previous_version(history, package_id, installed_version):
    """The version an update came from: the newest applied here before, older than the installed one."""
    installed = version_key(installed_version)
    versions = (entry.get("package_version") for entry in reversed(history) if _applied(entry, package_id))
    return next(
        (version for version in versions if isinstance(version, str) and version_key(version) < installed), None
    )


def _applied(entry, package_id):
    return _succeeded(entry, "apply") and entry.get("package_id") == package_id


def package_health(state, history, latest_releases):
    target = state.target
    if target is None:
        return ()
    health = []
    for ref in _installed(target):
        entry = last_validation(history, ref.id)
        latest = latest_releases.get(ref.id)
        finished = entry and entry.get("finished_at")
        status = entry and entry.get("status")
        health.append(
            PackageHealth(
                ref.id,
                ref.version,
                latest and latest.version,
                None if status == "success" and not finished else status,
                finished,
            )
        )
    return tuple(health)


def adopting(state, package_id):
    """A package not yet installed on an adopted VPS (one without Cloud-init from Studio), which may already run it.

    Its first apply may start from an older release and save the data it finds there first.
    """
    target = state.target
    return _bootstrapped(target) and target.desired_core is None and _installed_ref(target, package_id) is None


def install_offer(state, package, releases, context=_NO_CONTEXT):
    """The next apply of ``package`` as ``(Offer, None)``, or ``(None, hint)`` with the cause if there is none.

    ``releases`` are its ``(version, tag)`` pairs, oldest first. The adapter loads the offered release.
    """
    target = state.target
    if target is None:
        return None, "no_target" if package.kind == "core" or releases else None
    ref = _installed_ref(target, package.id)
    latest = releases[-1] if releases else None
    if context.chosen is not None and adopting(state, package.id):
        latest = next((item for item in releases if item[0] == context.chosen), latest)
    if ref is not None:
        return _update_offer(ref, latest, context.rebuilding)
    if package.kind == "app":
        return _app_offer(target, package, latest)
    return _core_offer(target, package, latest)


def _update_offer(ref, latest, rebuilding):
    """The offer for an installed package: in a rebuild its installed release, at other times a newer release."""
    if ref.id in rebuilding:  # a rebuild applies the installed version first (workflows.check_apply)
        return Offer(ref.version, ref.release_tag, ref.input_values, "rebuild"), None
    if latest is None or latest[0] == ref.version:
        return None, None
    return Offer(*latest, ref.input_values, "update"), None


def _app_offer(target, package, latest):
    """The first apply of an app: a release of the app, with its Core on the target."""
    if latest is None:
        return None, None
    if target.core is None or package.core != target.core.id:
        return None, "no_core"
    return Offer(*latest, {}, "install"), None


def _core_offer(target, package, latest):
    """The first apply of a Core after the bootstrap check: the Core of the Cloud-init, or the Core that is on an
    adopted VPS.
    """
    if target.core is not None:
        return None, None
    if not target.bootstrap_complete:
        return None, "bootstrap_first"
    desired = target.desired_core
    if desired is None:
        return (None, None) if latest is None else (Offer(*latest, {}, "adopt"), None)
    if desired.id != package.id:
        return None, None
    # Its newest release, as for an update: the version of the Cloud-init is only the start of the target.
    if latest is None:
        return None, "desired_missing"
    return Offer(*latest, desired.input_values, "install"), None


def rollback(package, operation, installed_version, *, snapshot):
    """The way back from a planned apply or remove, as Studio can actually offer it.

    An update with a safety point goes back by restoring it. One without (no persistent paths on either side)
    goes back to the installed version, which the package page then offers as the way back (``previous_version``).
    A Core cannot be removed, so its first apply is corrected by a fixed release.
    """
    if operation == "remove":  # with a safety point of its data (workflows.saves_before_remove)
        return Rollback("reinstall_restore" if snapshot else "reinstall", installed_version)
    if installed_version is None:
        return Rollback("fix_core" if package.kind == "core" else "remove_app")
    if package.version == installed_version:
        return Rollback("previous_values")
    if version_key(package.version) < version_key(installed_version):
        return Rollback("update_again", installed_version)
    return Rollback("restore_snapshot" if snapshot else "back", installed_version)


def package_step(offer, hint, facts):
    """The one next step a package page shows; the first that applies wins, an offered update before a failed check."""
    if facts.release_error:
        return "repair_release"
    if facts.recover_secrets:
        return "recover_secrets"
    if facts.working_ahead:
        return "release"
    if facts.git_error:
        return "repair_git"
    if offer is not None:
        return "apply"
    if not facts.installed:
        return hint or "release_required"
    return "validation_failed" if facts.check_failed else "current"


def next_action(facts):
    """The one step the overview leads to: the target's own steps (bootstrap, first Core, rebuild), then a failing
    package, then Git, updates, waiting packages and due checks.

    The first two need no GitHub, and a Git state must not hide them; the overview shows the GitHub status anyway.
    """
    if facts.state.source is None:
        return NextAction("connect_source")
    step = _target_step(facts)
    if step is not None:
        return step
    if facts.failed_installs:
        return NextAction("install_failed", package_id=facts.failed_installs[0])
    health = package_health(facts.state, facts.history, facts.latest_releases)
    failed = _failed_step(health)
    if failed is not None:
        return failed
    if facts.git.kind in ("unreachable", "diverged", "behind", "ahead", "dirty"):
        return NextAction("git_" + facts.git.kind)
    if facts.target is None:
        return NextAction("configure_target" if facts.has_released_core else "adopt_core_release")
    return _upkeep_step(health, facts.waiting)


def _target_step(facts):
    """The steps of the target itself: the bootstrap check, the first Core and a rebuild."""
    target = facts.target
    if target is None:
        return None
    if not target.bootstrap_complete:
        return NextAction("bootstrap")
    if target.core is not None:
        return _rebuild_step(target, rebuild(facts.state, facts.history, facts.snapshots))
    desired = target.desired_core
    if desired is None:
        return NextAction("adopt_core")
    latest = facts.latest_releases.get(desired.id)
    return NextAction("apply_core", package_id=desired.id, version=latest.version if latest else desired.version)


def _rebuild_step(target, steps):
    """The next step of a rebuild: the Core, then the data of the safety points, then the apps."""
    if steps.apply and steps.apply[0].id == target.core.id:
        return NextAction("rebuild_apply", package_id=steps.apply[0].id, version=steps.apply[0].version)
    if steps.restore:
        last = steps.restore[0]
        return NextAction(
            "rebuild_restore", package_id=last.info.package_id, created_at=last.info.created_at, snapshot=last.name
        )
    if steps.apply:
        # The Core is on the new server again: DNS must point to the new server before the first app starts.
        first = len(steps.apply) == len(target.apps)
        kind = "rebuild_first_app" if first else "rebuild_apply"
        return NextAction(kind, package_id=steps.apply[0].id, version=steps.apply[0].version)
    return None


def _failed_step(health):
    """A package with a check that did not pass, or its update as the repair."""
    failed = next((item for item in health if item.validation_failed), None)
    if failed is None:
        return None
    if failed.update_available:
        return NextAction("update", package_id=failed.package_id, version=failed.latest_version)
    return NextAction("validation_failed", failed_package_id=failed.package_id)


def _upkeep_step(health, waiting):
    """The first update, then the first package that waits for its install, then the first check that is due."""
    update = next((item for item in health if item.update_available), None)
    if update is not None:
        return NextAction("update", package_id=update.package_id, version=update.latest_version)
    if waiting:
        return NextAction("waiting", package_id=waiting[0])
    due = next((item for item in health if item.validation_due), None)
    if due is None:
        return NextAction("all_clear")
    return NextAction("stale_validation", failed_package_id=due.package_id)
