import unittest
from types import SimpleNamespace

from vpsmith.studio.common import _format_value
from vpsmith.studio.package_plans import _Plan, _plan_view


def package(kind="app", version="1.0.1", inputs=()):
    return SimpleNamespace(kind=kind, version=version, inputs=inputs, display_name="Demo")


def ref(version="1.0.0", values=None):
    return SimpleNamespace(version=version, input_values=values or {})


class FormatValueTests(unittest.TestCase):
    def test_formats_scalars(self):
        for value, text in ((None, "—"), (True, "ja"), (False, "nein"), ("example.com", "example.com")):
            self.assertEqual(_format_value(value), text)


class PlanViewTests(unittest.TestCase):
    def assert_view(self, view, **values):
        """The view has the value of each key.

        The checks keep the sequence of the keys. For `None`, the check is `assertIsNone`.
        """
        for key, value in values.items():
            if value is None:
                self.assertIsNone(view[key])
            else:
                self.assertEqual(view[key], value)

    def test_remove_plan_names_removal_and_skips_inputs(self):
        view = _plan_view(_Plan(package(), "remove", {}, ref("1.0.0"), False))
        self.assert_view(view, title="Demo entfernen", button="Demo entfernen", input_changes=[])
        self.assertIn("neu installierst", view["way_back"])
        # A remove that keeps the data as a safety point first goes back by restoring it.
        saved = _plan_view(_Plan(package(), "remove", {}, ref("1.0.0"), True))
        self.assertIn("mit Version 1.0.0 und dieser Sicherung", saved["way_back"])

    def test_install_labels_and_new_inputs(self):
        specs = (SimpleNamespace(id="hostname", label="Hostname"),)
        view = _plan_view(_Plan(package(inputs=specs), "apply", {"hostname": "n8n.example.com"}, None, False))
        self.assert_view(
            view,
            title="Demo 1.0.1 installieren",
            button="1.0.1 installieren",
            input_changes=[("Hostname", "—", "n8n.example.com")],
        )

    def test_update_shows_only_changed_inputs_and_snapshot_rollback(self):
        specs = (
            SimpleNamespace(id="hostname", label="Hostname"),
            SimpleNamespace(id="timezone", label="Timezone"),
        )
        view = _plan_view(
            _Plan(
                package(inputs=specs, version="1.0.1"),
                "apply",
                {"hostname": "neu.example.com", "timezone": "Europe/Berlin"},
                ref("1.0.0", {"hostname": "alt.example.com", "timezone": "Europe/Berlin"}),
                snapshot=True,
            )
        )
        self.assert_view(
            view,
            title="Demo auf 1.0.1 aktualisieren",
            button="1.0.1 installieren",
            input_changes=[("Hostname", "alt.example.com", "neu.example.com")],
        )
        self.assertIn("Sicherung, die vorher entsteht", view["way_back"])

    def test_reapply_same_version(self):
        view = _plan_view(_Plan(package(), "apply", {}, ref("1.0.1"), False))
        self.assert_view(view, title="Konfiguration von Demo ändern", button="Änderungen anwenden")
        self.assertIn("bisherigen Werten", view["way_back"])

    def test_core_first_apply(self):
        view = _plan_view(_Plan(package(kind="core"), "apply", {}, None, False))
        self.assert_view(view, title="Demo 1.0.1 installieren", note=None)
        # A Core cannot be removed, so the plan must not promise that way back.
        self.assertIn("Ein Core lässt sich nicht entfernen", view["way_back"])
        self.assertNotIn("wieder entfernst", view["way_back"])

    def test_an_update_without_safety_point_goes_back_on_the_package_page(self):
        view = _plan_view(_Plan(package(version="1.1.0"), "apply", {}, ref("1.0.0"), False))
        self.assertEqual(view["title"], "Demo auf 1.1.0 aktualisieren")
        self.assertIn("Zurück auf 1.0.0 kommst du auf der Seite des Packages", view["way_back"])

    def test_going_back_is_labelled_and_names_the_update_again(self):
        view = _plan_view(_Plan(package(version="1.0.0"), "apply", {}, ref("1.1.0"), False))
        self.assertEqual(view["title"], "Demo zurück auf 1.0.0")
        self.assertIn("wieder auf 1.1.0 aktualisieren", view["way_back"])

    def test_a_first_core_apply_of_a_newer_release_says_where_the_cloud_init_came_from(self):
        view = _plan_view(_Plan(package(kind="core", version="1.0.1"), "apply", {}, None, False), ref("1.0.0"))
        self.assertEqual(view["note"], "Die Cloud-init dieses Servers stammt aus 1.0.0.")
        same = _plan_view(_Plan(package(kind="core", version="1.0.0"), "apply", {}, None, False), ref("1.0.0"))
        self.assertIsNone(same["note"])


if __name__ == "__main__":
    unittest.main()
