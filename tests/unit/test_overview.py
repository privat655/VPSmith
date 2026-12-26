import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from vpsmith.platform.gitsync import GitStatus
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.overview import (
    STALE_VALIDATION_DAYS,
    GitSummary,
    OverviewFacts,
    Rollback,
    failed_install,
    last_validation,
    next_action,
    package_health,
    previous_version,
    rebuild,
    rollback,
    stale_snapshots,
    summarize_git,
)

NOW = datetime.now(UTC)


def iso(days_ago=0):
    return (NOW - timedelta(days=days_ago)).isoformat()


def entry(package_id="core-x", operation="validate", status="success", finished_at=None):
    return {
        "operation_id": "0" * 32,
        "operation": operation,
        "package_id": package_id,
        "package_version": "1.0.0",
        "status": status,
        "exit_code": 0,
        "log_path": "logs/x.log",
        "finished_at": iso() if finished_at is None else finished_at,
    }


def make_state(*, source=True, target=None):
    return State(
        project_name="p",
        source=GitSource(kind="local") if source else None,
        target=target,
    )


def ref(package_id, version="1.0.0"):
    return PackageRef.with_inputs(package_id, version, f"vpsmith/{package_id}/{version}", {})


def make_target(*, bootstrap=True, desired=None, core=None, apps=()):
    return TargetState(
        host="203.0.113.10", bootstrap_complete=bootstrap, desired_core=desired, core=core, apps=tuple(apps)
    )


def latest(package_id, version, kind="app"):
    return SimpleNamespace(id=package_id, version=version, kind=kind)


def action_for(*facts):
    return next_action(OverviewFacts(*facts))


class SummarizeGitTests(unittest.TestCase):
    def test_branches_map_to_kinds(self):
        cases = [
            (GitStatus("main", 0, 0, False), "clean"),
            (GitStatus("main", 2, 0, False), "ahead"),
            (GitStatus("main", 0, 3, False), "behind"),
            (GitStatus("main", 2, 3, False), "diverged"),
            (GitStatus("main", 0, 0, True), "dirty"),
        ]
        for status, kind in cases:
            self.assertEqual(summarize_git(status, None).kind, kind)
        self.assertEqual(summarize_git(None, "boom").kind, "unreachable")


class LastValidationTests(unittest.TestCase):
    def test_returns_newest_match_for_package(self):
        history = [entry(package_id="a", status="failed"), entry(package_id="b"), entry(package_id="a")]
        self.assertEqual(last_validation(history, "a")["status"], "success")
        self.assertEqual(last_validation(history, "a")["package_id"], "a")
        self.assertIsNone(last_validation(history, "missing"))

    def test_global_lookup_ignores_other_operations(self):
        history = [entry(operation="apply"), entry()]
        self.assertEqual(last_validation(history)["operation"], "validate")


def applied(version, status="success", package_id="demo-app"):
    return {**entry(package_id, "apply", status), "package_version": version}


class PreviousVersionTests(unittest.TestCase):
    def test_the_version_an_update_came_from_is_the_newest_applied_before_it(self):
        history = [applied("1.0.0"), applied("1.1.0"), applied("1.2.0", "failed"), applied("1.2.0")]
        self.assertEqual(previous_version(history, "demo-app", "1.2.0"), "1.1.0")
        # Back on 1.0.0 nothing older ran here; 1.1.0 and 1.2.0 come back as updates, not as a way back.
        self.assertIsNone(previous_version([*history, applied("1.0.0")], "demo-app", "1.0.0"))

    def test_failed_runs_other_packages_and_skipped_versions_do_not_count(self):
        history = [applied("1.0.0"), applied("1.1.0", "failed"), applied("1.0.5", package_id="other"), applied("1.2.0")]
        self.assertEqual(previous_version(history, "demo-app", "1.2.0"), "1.0.0")
        self.assertIsNone(previous_version([applied("1.2.0")], "demo-app", "1.2.0"))


class RollbackTests(unittest.TestCase):
    def test_the_way_back_is_one_studio_offers(self):
        cases = (
            (("core", "apply", None, "1.0.0", False), Rollback("fix_core")),
            (("app", "apply", None, "1.0.0", False), Rollback("remove_app")),
            (("app", "apply", "1.0.0", "1.0.0", False), Rollback("previous_values")),
            (("app", "apply", "1.1.0", "1.0.0", False), Rollback("update_again", "1.1.0")),
            (("app", "apply", "1.0.0", "1.1.0", True), Rollback("restore_snapshot", "1.0.0")),
            (("app", "apply", "1.0.0", "1.1.0", False), Rollback("back", "1.0.0")),
            (("app", "remove", "1.0.0", "1.0.0", False), Rollback("reinstall", "1.0.0")),
            (("app", "remove", "1.0.0", "1.0.0", True), Rollback("reinstall_restore", "1.0.0")),
        )
        for (kind, operation, installed, version, snapshot), expected in cases:
            with self.subTest(kind=kind, operation=operation, installed=installed, version=version):
                planned = SimpleNamespace(kind=kind, version=version)
                self.assertEqual(rollback(planned, operation, installed, snapshot=snapshot), expected)


class PackageHealthTests(unittest.TestCase):
    def test_fields_and_flags(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        history = [entry(package_id="app-y", status="failed", finished_at=iso(12))]
        releases = {"core-x": latest("core-x", "2.0.0", kind="core")}
        health = {item.package_id: item for item in package_health(state, history, releases)}
        self.assertTrue(health["core-x"].update_available)
        self.assertIsNone(health["core-x"].validation_status)
        self.assertTrue(health["app-y"].validation_failed)
        self.assertFalse(health["app-y"].update_available)
        self.assertEqual(health["app-y"].validation_age_days, 12)
        self.assertTrue(health["core-x"].validation_due)  # never validated
        self.assertFalse(health["app-y"].validation_due)

    def test_a_validation_falls_due_after_the_one_threshold(self):
        state = make_state(target=make_target(core=ref("core-x")))
        for days, due in ((STALE_VALIDATION_DAYS, False), (STALE_VALIDATION_DAYS + 1, True)):
            with self.subTest(days=days):
                [item] = package_health(state, [entry(finished_at=iso(days))], {})
                self.assertEqual(item.validation_due, due)

    def test_no_target_yields_no_rows(self):
        self.assertEqual(package_health(make_state(), [], {}), ())


class NextActionTests(unittest.TestCase):
    def test_without_source_connect_source_first(self):
        action = action_for(make_state(source=False), GitSummary("unconnected"), [], {}, False)
        self.assertEqual(action.kind, "connect_source")

    def test_target_setup_requires_released_core(self):
        state = make_state()
        self.assertEqual(action_for(state, GitSummary("clean"), [], {}, False).kind, "adopt_core_release")
        self.assertEqual(action_for(state, GitSummary("clean"), [], {}, True).kind, "configure_target")

    def test_the_targets_own_steps_come_before_git_states(self):
        # Bootstrap, the first Core and a rebuild need no GitHub, and a Git state must not hide them.
        bootstrap = make_state(target=make_target(bootstrap=False))
        self.assertEqual(action_for(bootstrap, GitSummary("unreachable"), [], {}, True).kind, "bootstrap")
        first_core = make_state(target=make_target(desired=ref("core-x")))
        self.assertEqual(action_for(first_core, GitSummary("dirty"), [], {}, True).kind, "apply_core")
        installed = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        new_server = [entry(operation="bootstrap", package_id="core-x", finished_at=iso(1))]
        for kind in ("unreachable", "diverged", "behind", "ahead", "dirty"):
            with self.subTest(kind=kind):
                self.assertEqual(action_for(installed, GitSummary(kind), new_server, {}, True).kind, "rebuild_apply")
                self.assertEqual(action_for(installed, GitSummary(kind), [], {}, True).kind, f"git_{kind}")
        # Without a target, Git still comes before the Core release and the target setup.
        self.assertEqual(action_for(make_state(), GitSummary("diverged"), [], {}, True).kind, "git_diverged")

    def test_bootstrap_before_core_apply(self):
        state = make_state(target=make_target(bootstrap=False))
        self.assertEqual(action_for(state, GitSummary("clean"), [], {}, True).kind, "bootstrap")
        state = make_state(target=make_target(core=None, desired=ref("core-x")))
        action = action_for(state, GitSummary("clean"), [], {}, True)
        self.assertEqual((action.kind, action.version), ("apply_core", "1.0.0"))
        newer = {"core-x": SimpleNamespace(version="1.1.0")}  # the newest release of the Cloud-init's Core
        self.assertEqual(action_for(state, GitSummary("clean"), [], newer, True).version, "1.1.0")
        self.assertEqual(
            action_for(make_state(target=make_target()), GitSummary("clean"), [], {}, True).kind, "adopt_core"
        )

    def test_a_failed_validation_beats_updates_of_other_packages(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        history = [entry(package_id="app-y", status="failed")]
        releases = {"core-x": latest("core-x", "2.0.0", kind="core")}
        action = action_for(state, GitSummary("clean"), history, releases, True)
        self.assertEqual((action.kind, action.failed_package_id), ("validation_failed", "app-y"))

    def test_its_own_update_beats_a_failed_validation(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        history = [entry(package_id="app-y", status="failed")]
        releases = {"core-x": latest("core-x", "2.0.0", kind="core"), "app-y": latest("app-y", "1.1.0")}
        action = action_for(state, GitSummary("clean"), history, releases, True)
        self.assertEqual((action.kind, action.package_id, action.version), ("update", "app-y", "1.1.0"))

    def test_a_failed_validation_beats_git_states(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        history = [entry(package_id="app-y", status="failed")]
        for kind in ("unreachable", "diverged", "behind", "ahead", "dirty"):
            with self.subTest(kind=kind):
                self.assertEqual(action_for(state, GitSummary(kind), history, {}, True).kind, "validation_failed")

    def test_waiting_packages_and_failed_installs_are_never_all_clear(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        fresh = [entry(package_id="core-x"), entry(package_id="app-y")]
        clean = GitSummary("clean")
        waiting = next_action(OverviewFacts(state, clean, fresh, {}, True, waiting=("app-y",)))
        self.assertEqual((waiting.kind, waiting.package_id), ("waiting", "app-y"))
        failed = next_action(
            OverviewFacts(state, clean, fresh, {}, True, waiting=("core-x",), failed_installs=("app-y",))
        )
        self.assertEqual((failed.kind, failed.package_id), ("install_failed", "app-y"))

    def test_an_install_counts_as_failed_until_the_next_one_succeeds(self):
        failed = entry(package_id="app-y", operation="apply", status="failed")
        self.assertEqual(failed_install([failed, entry(package_id="app-y")], "app-y"), failed)
        self.assertIsNone(failed_install([failed], "core-x"))
        for status in ("success", "partial"):  # a partial install is there, only its check failed
            self.assertIsNone(
                failed_install([failed, entry(package_id="app-y", operation="apply", status=status)], "app-y")
            )
        self.assertIsNone(failed_install([failed, entry(operation="bootstrap")], "app-y"))  # another server
        removed = entry(package_id="app-y", operation="remove")
        self.assertIsNone(failed_install([failed, removed], "app-y"))
        self.assertEqual(failed_install([failed, {**removed, "status": "failed"}], "app-y"), failed)

    def test_failed_then_stale_then_clear(self):
        core = ref("core-x")
        state = make_state(target=make_target(core=core, apps=(ref("app-y"),)))
        failed = [entry(package_id="core-x", status="failed", finished_at=iso(1))]
        self.assertEqual(action_for(state, GitSummary("clean"), failed, {}, True).kind, "validation_failed")
        stale = [entry(package_id="core-x", finished_at=iso(20)), entry(package_id="app-y", finished_at=iso(20))]
        self.assertEqual(action_for(state, GitSummary("clean"), stale, {}, True).kind, "stale_validation")
        fresh = [entry(package_id="core-x", finished_at=iso(1)), entry(package_id="app-y", finished_at=iso(1))]
        self.assertEqual(action_for(state, GitSummary("clean"), fresh, {}, True).kind, "all_clear")


def snapshot(package_id, days_ago, *, paths=("/srv/data",), restored_days_ago=None):
    """A listed safety point as BackupManager.snapshots returns it."""
    info = SimpleNamespace(package_id=package_id, created_at=iso(days_ago), persistent_paths=paths)
    restored = None if restored_days_ago is None else iso(restored_days_ago)
    return SimpleNamespace(name=f"{package_id}-{days_ago}", info=info, restored_at=restored)


class RebuildTests(unittest.TestCase):
    """After "Neuer Server" the next successful bootstrap starts the current target."""

    def setUp(self):
        self.state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"),)))
        self.old = [
            entry(operation="bootstrap", package_id="core-x", finished_at=iso(30)),
            entry(operation="apply", package_id="core-x", finished_at=iso(30)),
            entry(operation="apply", package_id="app-y", finished_at=iso(29)),
            entry(package_id="core-x", finished_at=iso(3)),
            entry(package_id="app-y", finished_at=iso(3)),
        ]
        self.history = [*self.old, entry(operation="bootstrap", package_id="core-x", finished_at=iso(2))]
        self.snapshots = [snapshot("app-y", 5), snapshot("core-x", 6), snapshot("app-y", 10)]

    def action(self, history, snapshots=()):
        return action_for(self.state, GitSummary("clean"), history, {}, True, snapshots)

    def test_an_ordinary_project_is_no_rebuild(self):
        self.assertFalse(rebuild(self.state, self.old, self.snapshots))
        self.assertEqual(self.action(self.old, self.snapshots).kind, "all_clear")
        legacy = [entry(operation="apply", package_id="core-x")]  # no recorded bootstrap at all
        self.assertFalse(rebuild(self.state, legacy, self.snapshots))

    def test_a_new_target_restores_the_core_before_applying_the_apps(self):
        steps = rebuild(self.state, self.history, self.snapshots)
        self.assertEqual([item.id for item in steps.apply], ["core-x", "app-y"])
        action = self.action(self.history, self.snapshots)
        self.assertEqual((action.kind, action.package_id, action.version), ("rebuild_apply", "core-x", "1.0.0"))
        self.assertIsNone(last_validation(self.history, "core-x"))  # the old server's validations say nothing
        history = [*self.history, entry(operation="apply", package_id="core-x", finished_at=iso(1))]
        action = self.action(history, self.snapshots)
        self.assertEqual((action.kind, action.package_id), ("rebuild_restore", "core-x"))
        restored = [snapshot("core-x", 6, restored_days_ago=0), snapshot("app-y", 5)]
        action = self.action(history, restored)
        self.assertEqual((action.kind, action.package_id), ("rebuild_first_app", "app-y"))  # names DNS

    def test_only_the_first_app_after_the_core_names_dns(self):
        state = make_state(target=make_target(core=ref("core-x"), apps=(ref("app-y"), ref("app-z"))))
        history = [*self.history, entry(operation="apply", package_id="core-x", finished_at=iso(1))]
        restored = [snapshot("core-x", 6, restored_days_ago=0)]
        first = action_for(state, GitSummary("clean"), history, {}, True, restored)
        self.assertEqual((first.kind, first.package_id), ("rebuild_first_app", "app-y"))
        history.append(entry(operation="apply", package_id="app-y", finished_at=iso(0)))
        second = action_for(state, GitSummary("clean"), history, {}, True, restored)
        self.assertEqual((second.kind, second.package_id), ("rebuild_apply", "app-z"))

    def test_then_each_package_gets_its_newest_safety_point_back(self):
        applied = [
            *self.history,
            entry(operation="apply", package_id="core-x", finished_at=iso(1)),
            entry(operation="apply", package_id="app-y", finished_at=iso(1)),
        ]
        steps = rebuild(self.state, applied, self.snapshots)
        self.assertEqual([item.name for item in steps.restore], ["core-x-6", "app-y-5"])
        action = self.action(applied, self.snapshots)
        self.assertEqual((action.kind, action.package_id), ("rebuild_restore", "core-x"))
        self.assertEqual((action.created_at, action.snapshot), (self.snapshots[1].info.created_at, "core-x-6"))
        restored = [snapshot("app-y", 5, restored_days_ago=0), snapshot("core-x", 0), snapshot("app-y", 10)]
        self.assertFalse(rebuild(self.state, applied, restored))  # restored, or a new safety point taken
        without_data = [snapshot("app-y", 5, paths=()), snapshot("core-x", 0)]
        self.assertFalse(rebuild(self.state, applied, without_data))

    def test_an_older_safety_point_restored_later_holds_the_last_data(self):
        applied = [
            *self.history,
            entry(operation="apply", package_id="core-x", finished_at=iso(1)),
            entry(operation="apply", package_id="app-y", finished_at=iso(1)),
        ]
        # On the old server, app-y-10 was restored after app-y-5 was taken: a restore first saves the state it
        # replaces, and that state must not come back on the new server.
        for restored_days_ago in (4, 5):  # in the same second, the restore finished after the safety point it took
            with self.subTest(restored_days_ago=restored_days_ago):
                snapshots = [
                    snapshot("app-y", 5),
                    snapshot("core-x", 6),
                    snapshot("app-y", 10, restored_days_ago=restored_days_ago),
                ]
                steps = rebuild(self.state, applied, snapshots)
                self.assertEqual([item.name for item in steps.restore], ["core-x-6", "app-y-10"])
        later = [snapshot("app-y", 3), snapshot("core-x", 6), snapshot("app-y", 10, restored_days_ago=4)]
        self.assertEqual([item.name for item in rebuild(self.state, applied, later).restore], ["core-x-6", "app-y-3"])

    def test_a_safety_point_in_the_second_of_the_bootstrap_belongs_to_the_current_target(self):
        moment = NOW.replace(microsecond=500_000)
        history = [
            entry(operation="bootstrap", package_id="core-x", finished_at=moment.isoformat()),
            entry(operation="apply", package_id="core-x", finished_at=moment.isoformat()),
            entry(operation="apply", package_id="app-y", finished_at=moment.isoformat()),
        ]
        same_second = SimpleNamespace(
            name="core-x-now",
            info=SimpleNamespace(
                package_id="core-x", created_at=moment.isoformat(timespec="seconds"), persistent_paths=("/srv/data",)
            ),
            restored_at=None,
        )
        self.assertFalse(rebuild(self.state, history, [same_second]))

    def test_until_the_new_target_is_bootstrapped_there_is_no_rebuild_step(self):
        state = make_state(target=make_target(bootstrap=False, core=ref("core-x"), apps=(ref("app-y"),)))
        self.assertFalse(rebuild(state, self.history, self.snapshots))
        self.assertEqual(action_for(state, GitSummary("clean"), self.history, {}, True).kind, "bootstrap")

    def test_stale_snapshots_name_missing_and_old_safety_points(self):
        snapshots = [snapshot("app-y", 3), snapshot("core-x", 9)]
        self.assertEqual(stale_snapshots(["core-x", "app-y", "app-z"], snapshots), (("core-x", 9), ("app-z", None)))


if __name__ == "__main__":
    unittest.main()
