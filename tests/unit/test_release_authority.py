"""Which releases Studio verifies freshly against GitHub and which against the project's release catalog."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vpsmith.platform.model import GitSource, State
from vpsmith.platform.state import save_state
from vpsmith.platform.workspace import Workspace


class ReleaseAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.path / "repo" / ".git").mkdir(parents=True)
        save_state(self.path, State("p", source=GitSource(kind="github", username="u", repository="r")))
        self.workspace = Workspace(self.path, self.path / "backups")
        self.workspace.__dict__["token"] = "synthetic-token"
        self.materialize = self.enterContext(mock.patch("vpsmith.platform.workspace.materialize_release"))

    def authority(self):
        return self.materialize.call_args.kwargs["authority"]

    def test_a_version_that_is_not_installed_is_verified_against_github(self):
        self.workspace.release("demo-app", "1.0.1")
        self.assertEqual(self.authority(), "github")

    def test_releases_that_ran_here_are_verified_against_the_release_catalog(self):
        self.workspace.known_release("demo-app", "1.0.0")
        self.assertEqual(self.authority(), "local")
        # Restore and the rebuild resolve the installed release and the safety point's release this way.
        self.assertEqual(self.workspace.backups(with_target=False).tools.release_resolver, self.workspace.known_release)


if __name__ == "__main__":
    unittest.main()
