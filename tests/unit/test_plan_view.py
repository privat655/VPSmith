import unittest
from types import SimpleNamespace

from vpsmith.studio.common import _format_value
from vpsmith.studio.package_plans import _Plan, _plan_view


def package(kind="app", version="1.0.1", inputs=()):
    return SimpleNamespace(kind=kind, version=version, inputs=inputs)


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
        self.assert_view(view, label="App entfernen", old="1.0.0", new=None, input_changes=[])
        self.assertIn("neu installieren", view["rollback"])
        # A remove that keeps the data as a safety point first goes back by restoring it.
        saved = _plan_view(_Plan(package(), "remove", {}, ref("1.0.0"), True))
        self.assertIn("Version 1.0.0 neu installieren und den Sicherheitspunkt", saved["rollback"])

    def test_install_labels_and_new_inputs(self):
        specs = (SimpleNamespace(id="hostname", label="Hostname"),)
        view = _plan_view(_Plan(package(inputs=specs), "apply", {"hostname": "n8n.example.com"}, None, False))
        self.assert_view(view, label="App installieren", old=None, input_changes=[("Hostname", "—", "n8n.example.com")])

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
            label="Auf 1.0.1 aktualisieren",
            old="1.0.0",
            new="1.0.1",
            input_changes=[("Hostname", "alt.example.com", "neu.example.com")],
        )
        self.assertIn("Sicherheitspunkt", view["rollback"])

    def test_reapply_same_version(self):
        view = _plan_view(_Plan(package(), "apply", {}, ref("1.0.1"), False))
        self.assertEqual(view["label"], "Änderung anwenden")
        self.assertIn("bisherigen Werten", view["rollback"])

    def test_core_first_apply(self):
        view = _plan_view(_Plan(package(kind="core"), "apply", {}, None, False))
        self.assert_view(view, label="Core anwenden", note=None)
        # A Core cannot be removed, so the plan must not promise that way back.
        self.assertIn("Ein Core lässt sich nicht entfernen", view["rollback"])
        self.assertNotIn("Package entfernen", view["rollback"])

    def test_an_update_without_safety_point_goes_back_on_the_package_page(self):
        view = _plan_view(_Plan(package(version="1.1.0"), "apply", {}, ref("1.0.0"), False))
        self.assertEqual(view["label"], "Auf 1.1.0 aktualisieren")
        self.assertIn("„Zurück auf 1.0.0“", view["rollback"])

    def test_going_back_is_labelled_and_names_the_update_again(self):
        view = _plan_view(_Plan(package(version="1.0.0"), "apply", {}, ref("1.1.0"), False))
        self.assertEqual(view["label"], "Zurück auf 1.0.0")
        self.assertIn("wieder auf 1.1.0 aktualisieren", view["rollback"])

    def test_a_first_core_apply_of_a_newer_release_says_where_the_cloud_init_came_from(self):
        view = _plan_view(_Plan(package(kind="core", version="1.0.1"), "apply", {}, None, False), ref("1.0.0"))
        self.assertIn("Die Cloud-init dieses VPS stammt aus 1.0.0.", view["note"])
        self.assertIn("gilt das erst beim nächsten Neuaufbau", view["note"])
        same = _plan_view(_Plan(package(kind="core", version="1.0.0"), "apply", {}, None, False), ref("1.0.0"))
        self.assertIsNone(same["note"])


if __name__ == "__main__":
    unittest.main()
