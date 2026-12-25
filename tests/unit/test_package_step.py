"""The next step a package page shows, and which release it offers to apply."""

import unittest
from types import SimpleNamespace

from vpsmith.platform.model import PackageRef, State, TargetState
from vpsmith.platform.overview import Offer, OfferContext, PackageFacts, adopting, install_offer, package_step


def ref(package_id, version="1.0.0", **inputs):
    return PackageRef.with_inputs(package_id, version, f"vpsmith/{package_id}/{version}", inputs)


def releases(package_id, *versions):
    return tuple((version, f"vpsmith/{package_id}/{version}") for version in versions)


CORE = SimpleNamespace(id="core-x", kind="core", core=None)
APP = SimpleNamespace(id="app-y", kind="app", core="core-x")


def state(**target):
    return State("p", target=TargetState("203.0.113.20", **target))


class InstallOfferTests(unittest.TestCase):
    def test_without_a_target_only_a_core_or_a_released_app_points_to_the_setup(self):
        self.assertEqual(install_offer(State("p"), CORE, ()), (None, "no_target"))
        self.assertEqual(install_offer(State("p"), APP, releases("app-y", "1.0.0")), (None, "no_target"))
        self.assertEqual(install_offer(State("p"), APP, ()), (None, None))

    def test_an_installed_app_or_core_offers_a_newer_release_with_its_inputs(self):
        target = state(bootstrap_complete=True, core=ref("core-x"), apps=(ref("app-y", zone="UTC"),))
        self.assertEqual(install_offer(target, APP, releases("app-y", "1.0.0")), (None, None))
        self.assertEqual(install_offer(target, APP, ()), (None, None))
        self.assertEqual(
            install_offer(target, APP, releases("app-y", "1.0.0", "1.1.0")),
            (Offer("1.1.0", "vpsmith/app-y/1.1.0", {"zone": "UTC"}, "Auf 1.1.0 aktualisieren"), None),
        )
        core = state(bootstrap_complete=True, core=ref("core-x", zone="UTC"))
        self.assertEqual(
            install_offer(core, CORE, releases("core-x", "1.0.0", "1.0.1")),
            (Offer("1.0.1", "vpsmith/core-x/1.0.1", {"zone": "UTC"}, "Auf 1.0.1 aktualisieren"), None),
        )

    def test_a_rebuilt_target_gets_the_installed_version_back_first(self):
        target = state(bootstrap_complete=True, core=ref("core-x"), apps=(ref("app-y", zone="UTC"),))
        self.assertEqual(
            install_offer(target, APP, releases("app-y", "1.0.0", "1.1.0"), OfferContext(rebuilding={"app-y"})),
            (Offer("1.0.0", "vpsmith/app-y/1.0.0", {"zone": "UTC"}, "Neuaufbau: anwenden"), None),
        )

    def test_an_app_needs_its_core_and_a_release(self):
        released = releases("app-y", "1.0.0")
        self.assertEqual(install_offer(state(bootstrap_complete=True), APP, released), (None, "no_core"))
        other = state(bootstrap_complete=True, core=ref("core-z"))
        self.assertEqual(install_offer(other, APP, released), (None, "no_core"))
        matching = state(bootstrap_complete=True, core=ref("core-x"))
        self.assertEqual(install_offer(matching, APP, ()), (None, None))
        self.assertEqual(
            install_offer(matching, APP, released), (Offer("1.0.0", "vpsmith/app-y/1.0.0", {}, "Installieren"), None)
        )

    def test_a_first_core_follows_the_bootstrap_and_offers_the_newest_release_of_the_cloud_init_core(self):
        released = releases("core-x", "1.0.0", "1.1.0")
        self.assertEqual(install_offer(state(core=ref("core-z")), CORE, released), (None, None))
        self.assertEqual(install_offer(state(), CORE, released), (None, "bootstrap_first"))
        # The Cloud-init came from 1.0.0; a newer release can fix it without a new VPS.
        desired = ref("core-x", "1.0.0", domain="example.com")
        self.assertEqual(
            install_offer(state(bootstrap_complete=True, desired_core=desired), CORE, released),
            (Offer("1.1.0", "vpsmith/core-x/1.1.0", {"domain": "example.com"}, "Core anwenden"), None),
        )
        self.assertEqual(
            install_offer(state(bootstrap_complete=True, desired_core=desired), CORE, ()), (None, "desired_missing")
        )
        other = ref("core-z")
        self.assertEqual(
            install_offer(state(bootstrap_complete=True, desired_core=other), CORE, released), (None, None)
        )

    def test_an_adopted_vps_takes_the_newest_core_release(self):
        adopted = state(bootstrap_complete=True)
        self.assertEqual(install_offer(adopted, CORE, ()), (None, None))
        self.assertEqual(
            install_offer(adopted, CORE, releases("core-x", "1.0.0", "1.1.0")),
            (Offer("1.1.0", "vpsmith/core-x/1.1.0", {}, "Bestand übernehmen"), None),
        )

    def test_an_adoption_may_start_from_the_release_the_vps_runs(self):
        released = releases("app-y", "1.0.0", "1.1.0")
        adopted = state(bootstrap_complete=True, core=ref("core-x"))
        self.assertEqual(
            install_offer(adopted, APP, released, OfferContext(chosen="1.0.0")),
            (Offer("1.0.0", "vpsmith/app-y/1.0.0", {}, "Installieren"), None),
        )
        self.assertEqual(
            install_offer(adopted, APP, released, OfferContext(chosen="9.9.9"))[0].version,  # unknown
            "1.1.0",
        )
        core = install_offer(
            state(bootstrap_complete=True), CORE, releases("core-x", "1.0.0", "1.1.0"), OfferContext(chosen="1.0.0")
        )
        self.assertEqual(core[0], Offer("1.0.0", "vpsmith/core-x/1.0.0", {}, "Bestand übernehmen"))
        # Only an adoption chooses: a VPS set up from Studio's Cloud-init, or an update, gets the newest release.
        set_up = state(bootstrap_complete=True, core=ref("core-x"), desired_core=ref("core-x"))
        self.assertEqual(install_offer(set_up, APP, released, OfferContext(chosen="1.0.0"))[0].version, "1.1.0")
        installed = state(bootstrap_complete=True, core=ref("core-x"), apps=(ref("app-y"),))
        self.assertEqual(install_offer(installed, APP, released, OfferContext(chosen="1.0.0"))[0].version, "1.1.0")

    def test_only_a_package_not_yet_installed_on_an_adopted_vps_is_adopted(self):
        adopted = state(bootstrap_complete=True, core=ref("core-x"))
        self.assertTrue(adopting(adopted, "app-y"))
        self.assertFalse(adopting(adopted, "core-x"))  # installed
        self.assertTrue(adopting(state(bootstrap_complete=True), "core-x"))
        self.assertFalse(adopting(state(), "core-x"))  # before the bootstrap check
        self.assertFalse(adopting(state(bootstrap_complete=True, desired_core=ref("core-x")), "core-x"))
        self.assertFalse(adopting(State("p"), "core-x"))


class PackageStepTests(unittest.TestCase):
    OFFER = Offer("1.1.0", "vpsmith/app-y/1.1.0", {}, "Auf 1.1.0 aktualisieren")

    def step(self, offer=None, hint=None, **facts):
        flags = dict.fromkeys(("release_error", "recover_secrets", "working_ahead", "git_error", "check_failed"), False)
        return package_step(offer, hint, PackageFacts(**{"installed": True, **flags, **facts}))

    def test_the_first_matching_step_wins(self):
        everything = {
            "release_error": True,
            "recover_secrets": True,
            "working_ahead": True,
            "git_error": True,
            "check_failed": True,
        }
        for step in ("repair_release", "recover_secrets", "release", "repair_git"):
            with self.subTest(step=step):
                self.assertEqual(self.step(self.OFFER, **everything), step)
                everything.pop(next(iter(everything)))
        self.assertEqual(self.step(self.OFFER, **everything), "apply")  # an update comes before a failed check
        self.assertEqual(self.step(**everything), "validation_failed")

    def test_without_an_offer_an_installed_package_is_current_and_otherwise_the_hint_says_why(self):
        self.assertEqual(self.step(), "current")
        self.assertEqual(self.step(self.OFFER, installed=False), "apply")
        self.assertEqual(self.step(installed=False, check_failed=True), "release_required")
        for hint in ("no_target", "bootstrap_first", "desired_missing", "no_core"):
            with self.subTest(hint=hint):
                self.assertEqual(self.step(hint=hint, installed=False), hint)


if __name__ == "__main__":
    unittest.main()
