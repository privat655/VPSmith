"""Support for the tests of the package pages: a project with the package `demo-app` in a Git repository."""

import contextlib
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from support import StudioTestBase, authorized_client, plan_token

from vpsmith.platform import gitsync
from vpsmith.platform.history import HistoryEntry, append_history
from vpsmith.platform.model import GitSource, PackageRef, State, TargetState
from vpsmith.platform.releases import adopt_repository_releases
from vpsmith.platform.secrets import ensure_secret_values
from vpsmith.platform.state import load_state, save_state

PAT_SECRET = "__vpsmith_github_pat"
REMOTE_GIT = {"fetch", "ls-remote", "pull", "push"}
MODULE = (
    "schema: 1\nid: demo-app\nkind: app\nversion: {version}\ndisplay_name: Demo\n"
    "core: core-x\nrequires: []\ninputs: []\nsecrets: []\npersistent_paths: []\n"
)
WITH_INPUT = MODULE.replace("inputs: []", "inputs:\n  - id: greeting\n    type: string\n    required: true")
WITH_DATA = MODULE.replace("persistent_paths: []", "persistent_paths:\n  - /srv/demo-app/data")


def git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def release_ref(package_id, version="1.0.0", values=None):
    """The release `version` of the package, with the input values."""
    return PackageRef.with_inputs(package_id, version, f"vpsmith/{package_id}/{version}", values or {})


@contextlib.contextmanager
def remote_git_fails(error, message):
    """Each remote Git command raises `error(message)`. The local Git commands operate as usual."""
    local_git = gitsync._git

    def local_only(repo, arguments, **kwargs):
        if arguments[0] in REMOTE_GIT:
            raise error(message)
        return local_git(repo, arguments, **kwargs)

    with mock.patch.object(gitsync, "_git", side_effect=local_only):
        yield


class PackageTestBase(StudioTestBase):
    """The project `pkg` in Local Git mode. Its repository has one commit with `demo-app` 1.0.0."""

    def setUp(self):
        self.app = self.build_app()
        self.assertEqual(self.new_project("pkg").status_code, 302)
        self.project = Path(self.app.config["VPSMITH_DATA_DIR"]) / "open" / "pkg"
        self.repo = self.project / "repo"
        self.repo.mkdir()
        git("init", "-b", "main", cwd=self.repo)
        git("config", "user.email", "t@example.com", cwd=self.repo)
        git("config", "user.name", "t", cwd=self.repo)
        self.write_package()
        self.commit("init")
        save_state(self.project, State(project_name="pkg", source=GitSource(kind="local")))

    def enable_github_remote(self):
        self.bare = Path(self.app.config["VPSMITH_DATA_DIR"]) / "origin.git"
        git("init", "--bare", "-b", "main", str(self.bare), cwd=self.project)
        git("remote", "add", "origin", str(self.bare), cwd=self.repo)
        git("push", "--set-upstream", "origin", "main", cwd=self.repo)
        source = GitSource(kind="github", username="u", repository="r")
        save_state(self.project, State(project_name="pkg", source=source))
        ensure_secret_values(self.project, {PAT_SECRET: "dummy"}, ())

    def write_package(self, version="1.0.0", manifest=None):
        package = self.repo / "packages" / "demo-app"
        (package / "ansible").mkdir(parents=True, exist_ok=True)
        (package / "module.yaml").write_text(manifest or MODULE.format(version=version), encoding="utf-8")
        self.write_playbooks("apply", "validate", "remove")

    def write_playbooks(self, *names):
        """Write a stub playbook of `demo-app` for each name."""
        ansible = self.repo / "packages/demo-app/ansible"
        for name in names:
            (ansible / f"{name}.yml").write_text("---\n- name: stub\n", encoding="utf-8")

    def commit(self, message):
        """Make a commit of all the changes in the repository."""
        git("add", ".", cwd=self.repo)
        git("commit", "-m", message, cwd=self.repo)

    def commit_file(self, path, content, message):
        """Write `content` to the file. Make a commit of all the changes in the repository. Give the new commit."""
        path.write_text(content, encoding="utf-8")
        self.commit(message)
        return git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def head(self, repo=None):
        return git("rev-parse", "main", cwd=repo or self.repo).stdout.strip()

    def tag_head(self, version):
        """Tag the last commit as the release `version` of `demo-app`. The release catalog trusts the tag."""
        git("tag", f"vpsmith/demo-app/{version}", cwd=self.repo)
        adopt_repository_releases(self.repo, None)

    def tag_release(self, version, message, manifest=None):
        self.write_package(version=version, manifest=manifest)
        git("add", ".", cwd=self.repo)
        if git("diff", "--cached", "--quiet", cwd=self.repo, check=False).returncode:
            git("commit", "-m", message, cwd=self.repo)
        self.tag_head(version)
        if git("remote", cwd=self.repo).stdout.strip():
            git("push", "origin", "main", cwd=self.repo)
            git("push", "origin", f"vpsmith/demo-app/{version}", cwd=self.repo)

    def push_from_elsewhere(self, relative, content):
        """Push a commit from a different clone, as a second station or the web editor of GitHub can do."""
        other = Path(self.enterContext(tempfile.TemporaryDirectory())) / "other"
        git("clone", "-q", str(self.bare), str(other), cwd=self.project)
        git("config", "user.email", "o@example.com", cwd=other)
        git("config", "user.name", "o", cwd=other)
        (other / relative).write_text(content, encoding="utf-8")
        git("commit", "-qam", f"Edit {relative} elsewhere", cwd=other)
        git("push", "-q", "origin", "main", cwd=other)

    def post_form(self, url, **form):
        return self.post(url, **form, _csrf=self.csrf())

    def post_from_second_client(self, path, token):
        """Send the CSRF token from a second client with the access cookie. Give the status code."""
        with authorized_client(self.app) as client:
            return client.post(path, data={"_csrf": token}, headers={"Origin": "http://localhost"}).status_code

    def plan_release(self):
        """Plan the release of `demo-app`. Give the token of the signed plan."""
        plan = self.post_form("/project/release/demo-app/plan")
        self.assertEqual(plan.status_code, 200)
        return plan_token(plan.text)

    def save_target(self, **target):
        """Save the project in Local Git mode with this target."""
        source = GitSource(kind="local")
        save_state(self.project, State(project_name="pkg", source=source, target=TargetState(**target)))

    def install(self, version, *, applied, values=None):
        """Put `demo-app` in `version` on a target that is ready.

        The history gets an `apply` entry for each version in `applied`, the oldest first.
        """
        ref = release_ref("demo-app", version, values)
        target = TargetState(host="203.0.113.5", bootstrap_complete=True, core=release_ref("core-x"), apps=(ref,))
        save_state(self.project, State(project_name="pkg", source=load_state(self.project).source, target=target))
        for number, run in enumerate(applied):
            operation_id = f"{number:032x}"
            entry = HistoryEntry(operation_id, "apply", "demo-app", run, "success", 0, f"logs/{operation_id}.log")
            append_history(self.project, entry)

    def assert_location(self, response, suffix):
        """The location of the response ends with the suffix."""
        self.assertTrue(response.headers["Location"].endswith(suffix))

    def assert_redirect(self, response, suffix):
        """The response is a redirect to a location that ends with the suffix."""
        self.assertEqual(response.status_code, 302)
        self.assert_location(response, suffix)

    def assert_untouched(self, commit):
        """The branch `main` is at the commit, without changes. Studio left no worktree and no scratch folder."""
        self.assertEqual(self.head(), commit)
        self.assertEqual(git("status", "--porcelain", cwd=self.repo).stdout, "")
        self.assertEqual(len(git("worktree", "list", cwd=self.repo).stdout.splitlines()), 1)
        self.assertEqual(list(self.project.glob("vpsmith-*")), [])
