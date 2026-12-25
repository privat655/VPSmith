import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from vpsmith.platform.gitsync import (
    GitBehindError,
    GitRepo,
    GitSyncError,
    clone_repository,
    commit_changes,
    local_status,
    rebase_onto_origin,
    synchronize,
)
from vpsmith.platform.manifest import PackageError, load_package, working_packages
from vpsmith.platform.releases import ReleaseRef, ReleaseSource, create_release, list_releases, materialize_release

TOKEN = "synthetic-github-token"


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def write_package(repo: Path, package_id: str, version: str):
    package = repo / "packages" / package_id
    (package / "ansible").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "id": package_id,
        "kind": "core",
        "version": version,
        "display_name": package_id,
        "platform": {"os": "ubuntu", "release": "26.04", "arch": "amd64"},
        "inputs": [],
        "secrets": [],
        "persistent_paths": [],
    }
    (package / "module.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    for name in ("ansible/apply.yml", "ansible/validate.yml"):
        (package / name).write_text("---\n- name: noop\n", encoding="utf-8")
    (package / "cloud-init.yaml.j2").write_text("#cloud-config\npackages: []\n", encoding="utf-8")


class ReleaseFlowIntegrationTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("git") is None:
            self.fail("integration test requires: git")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.token = None
        self.project = Path(self._tmp.name) / "open" / "project"
        self.project.mkdir(parents=True)
        self.repo = self.project / "repo"
        git(self.project, "init", "-q", "-b", "main", "repo")
        git(self.repo, "config", "user.name", "Integration")
        git(self.repo, "config", "user.email", "integration@localhost")
        write_package(self.repo, "core-test", "1.0.0")

    def release_on_origin(self):
        """Connect a new bare `origin`, and push a reviewed commit and its release to it.

        Return `origin`, the package and the tag.
        """
        origin = Path(self._tmp.name) / "origin.git"
        git(Path(self._tmp.name), "init", "--bare", "-q", "-b", "main", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        reviewed = commit_changes(GitRepo(self.repo, TOKEN), "Reviewed change\n", push=True)
        package, tag = create_release(
            ReleaseSource(GitRepo(self.repo, TOKEN), remote=True), "core-test", expected_commit=reviewed
        )
        return origin, package, tag

    def clone_origin(self, origin):
        """A second clone of `origin` with an author of its own, for changes that do not come from Studio."""
        other = Path(self._tmp.name) / "other"
        git(Path(self._tmp.name), "clone", "-q", str(origin), str(other))
        git(other, "config", "user.name", "Other")
        git(other, "config", "user.email", "other@localhost")
        return other

    def assert_local_tag(self, tag):
        """Git knows the tag, and the repository has no remote."""
        self.assertTrue(git(self.repo, "rev-parse", "--verify", "-q", tag))
        self.assertEqual(git(self.repo, "remote"), "")

    def assert_not_released(self, head):
        """HEAD stays at `head`, and there is no tag of version 1.0.1."""
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "tag", "--list", "vpsmith/core-test/1.0.1"), "")

    def assert_clean_checkout(self):
        """`git status` shows no change, and the release left no worktree of its own."""
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def assert_untrusted_on_github(self, package, tag):
        """`materialize_release` with GitHub as the authority does not accept the tag."""
        with self.assertRaises((PackageError, GitSyncError)):
            materialize_release(
                self.project,
                GitRepo(self.repo, TOKEN),
                ReleaseRef("core-test", package.version, tag),
                authority="github",
            )

    def test_local_release_tag_materializes_and_is_immutable(self):
        source = ReleaseSource(GitRepo(self.repo, self.token), remote=False)
        package, tag = create_release(source, "core-test")
        self.assertEqual(tag, "vpsmith/core-test/1.0.0")
        self.assertEqual([tag for _version, tag in list_releases(source, "core-test")], [tag])
        self.assert_local_tag(tag)

        materialized = materialize_release(
            self.project, source.git_repo, ReleaseRef("core-test", "1.0.0", tag), authority="local"
        )
        self.assertEqual(materialized.release_tag, tag)
        self.assertEqual(load_package(self.project / "releases" / "core-test" / "1.0.0").version, "1.0.0")

        with self.assertRaises(PackageError):
            create_release(source, "core-test", release_version="1.0.0", expected_commit="0" * 40)

    def test_authoritative_materialization_replaces_modified_release_cache(self):
        """Cached release files (for example from an imported B2) are never trusted over the Git tag."""
        _package, tag = create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")
        cached = materialize_release(
            self.project, GitRepo(self.repo, self.token), ReleaseRef("core-test", "1.0.0", tag), authority="local"
        )
        reviewed = (cached.path / "ansible" / "apply.yml").read_text(encoding="utf-8")
        (cached.path / "ansible" / "apply.yml").write_text("- hosts: all\n  tasks: [NOT-IN-GIT]\n")
        (cached.path / "ansible" / "extra.yml").write_text("NOT-IN-GIT\n")
        observed = materialize_release(
            self.project, GitRepo(self.repo, self.token), ReleaseRef("core-test", "1.0.0", tag), authority="observation"
        )
        self.assertNotEqual(observed.path, cached.path)
        again = materialize_release(
            self.project, GitRepo(self.repo, self.token), ReleaseRef("core-test", "1.0.0", tag), authority="local"
        )
        self.assertEqual((again.path / "ansible" / "apply.yml").read_text(encoding="utf-8"), reviewed)
        self.assertFalse((again.path / "ansible" / "extra.yml").exists())

    def test_second_release_bumps_patch_version_and_diffs(self):
        from vpsmith.platform.gitsync import diff_refs

        first, first_tag = create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")
        write_package(self.repo, "core-test", "1.0.0")
        (self.repo / "packages" / "core-test" / "ansible" / "apply.yml").write_text(
            "---\n- name: changed\n", encoding="utf-8"
        )
        manifest = self.repo / "packages" / "core-test" / "module.yaml"
        manifest.write_text(manifest.read_text(encoding="utf-8") + "# keep this comment\n", encoding="utf-8")
        second, second_tag = create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")
        self.assertEqual(second.version, "1.0.1")
        self.assertEqual(second_tag, "vpsmith/core-test/1.0.1")
        diff = diff_refs(GitRepo(self.repo, self.token), first_tag, second_tag, "core-test")
        self.assertIn("-- name: noop", diff)
        self.assertIn("+- name: changed", diff)
        self.assertIn("# keep this comment", manifest.read_text(encoding="utf-8"))

    def test_restored_older_manifest_still_releases_above_latest_version(self):
        create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")
        write_package(self.repo, "core-test", "1.0.0")
        second, _tag = create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")
        self.assertEqual(second.version, "1.0.1")
        write_package(self.repo, "core-test", "0.9.0")

        restored, tag = create_release(ReleaseSource(GitRepo(self.repo, self.token), remote=False), "core-test")

        self.assertEqual(restored.version, "1.0.2")
        self.assertEqual(tag, "vpsmith/core-test/1.0.2")

    def test_confirmed_release_tags_reviewed_tree_plus_only_version_bump(self):
        create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        playbook = self.repo / "packages/core-test/ansible/apply.yml"
        playbook.write_text("- hosts: managed\n  gather_facts: false\n  tasks: []\n")
        reviewed = commit_changes(GitRepo(self.repo, None), "Reviewed change\n", push=False)
        package, tag = create_release(
            ReleaseSource(GitRepo(Path(os.path.relpath(self.repo)), None), remote=False),
            "core-test",
            expected_commit=reviewed,
            release_version="1.0.1",
        )
        self.assertEqual(git(self.repo, "diff", "--name-only", reviewed, tag), "packages/core-test/module.yaml")
        self.assertEqual(
            git(self.repo, "show", f"{tag}:packages/core-test/ansible/apply.yml"), playbook.read_text().strip()
        )
        self.assertEqual(git(self.repo, "rev-parse", f"{tag}^"), reviewed)
        self.assertEqual(git(self.repo, "rev-parse", tag), package.release_commit)
        self.assert_clean_checkout()

    def test_source_edit_during_release_is_retained_and_prevents_tag(self):
        from vpsmith.platform.tools import run

        create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        reviewed = git(self.repo, "rev-parse", "HEAD")
        later = self.repo / "packages/core-test/later.txt"

        def execute(argv, **kwargs):
            result = run(argv, **kwargs)
            if "worktree" in argv and "add" in argv:
                later.write_text("unreviewed change\n")
            return result

        with self.assertRaisesRegex(GitSyncError, "changed since the release plan"):
            create_release(
                ReleaseSource(GitRepo(self.repo, None, execute), remote=False), "core-test", expected_commit=reviewed
            )
        self.assertEqual(later.read_text(), "unreviewed change\n")
        self.assertEqual(git(self.repo, "tag", "--list", "vpsmith/core-test/1.0.1"), "")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), reviewed)
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(list(self.project.glob("vpsmith-release-*")), [])

    def test_remote_release_verifies_tag_and_blocks_when_remote_advances(self):
        origin, package, tag = self.release_on_origin()
        self.assertEqual(git(origin, "rev-parse", tag), package.release_commit)
        self.assertEqual(git(origin, "rev-parse", "main"), package.release_commit)
        mirror = Path(self._tmp.name) / "mirror"
        shutil.copytree(self.repo, mirror)
        (mirror / "later.txt").write_text("remote change\n")
        commit_changes(GitRepo(mirror, TOKEN), "Remote change\n", push=True)
        with self.assertRaisesRegex(GitSyncError, "synchronize"):
            create_release(
                ReleaseSource(GitRepo(self.repo, TOKEN), remote=True),
                "core-test",
                expected_commit=package.release_commit,
            )
        self.assert_not_released(package.release_commit)

    def test_tags_pushed_outside_studio_are_not_releases(self):
        origin, package, tag = self.release_on_origin()
        other = self.clone_origin(origin)
        write_package(other, "core-test", "9.0.0")
        git(other, "commit", "-qam", "Outside release")
        for outside in ("vpsmith/core-test/9.0.0", "vpsmith/unreviewed/1.0.0"):
            git(other, "tag", outside)
            git(other, "push", "-q", "origin", outside)
        synchronize(GitRepo(self.repo, TOKEN))
        self.assertEqual(
            list_releases(ReleaseSource(GitRepo(self.repo, TOKEN), remote=True), "core-test"), ((package.version, tag),)
        )
        self.assertEqual(
            list_releases(ReleaseSource(GitRepo(self.repo, TOKEN), remote=True), "core-test", observed=True),
            ((package.version, tag),),
        )
        with self.assertRaisesRegex(PackageError, "not created by Studio"):
            materialize_release(
                self.project,
                GitRepo(self.repo, TOKEN),
                ReleaseRef("core-test", "9.0.0", "vpsmith/core-test/9.0.0"),
                authority="github",
            )
        self.assertEqual(
            materialize_release(
                self.project,
                GitRepo(self.repo, TOKEN),
                ReleaseRef("core-test", package.version, tag),
                authority="github",
            ).release_commit,
            package.release_commit,
        )
        # Rewriting an adopted tag on origin is also rejected.
        git(other, "tag", "-f", tag)
        git(other, "push", "-qf", "origin", tag)
        self.assert_untrusted_on_github(package, tag)

    def test_a_tag_rewritten_on_github_never_blocks_sync_and_stays_untrusted(self):
        origin, package, tag = self.release_on_origin()
        other = self.clone_origin(origin)
        (other / "notes.txt").write_text("outside change\n", encoding="utf-8")
        git(other, "add", "notes.txt")
        git(other, "commit", "-qm", "Outside change")
        git(other, "push", "-q", "origin", "main")
        git(other, "tag", "-f", tag)
        git(other, "push", "-qf", "origin", tag)

        status = synchronize(GitRepo(self.repo, TOKEN))

        self.assertTrue(status.tags_rejected)
        self.assertEqual((status.ahead, status.behind), (0, 0))
        self.assertTrue((self.repo / "notes.txt").is_file())
        self.assertEqual(git(self.repo, "rev-parse", f"{tag}^{{commit}}"), package.release_commit)
        installed = materialize_release(
            self.project, GitRepo(self.repo, TOKEN), ReleaseRef("core-test", package.version, tag), authority="local"
        )
        self.assertEqual(installed.release_commit, package.release_commit)
        self.assert_untrusted_on_github(package, tag)

    def test_a_commit_while_github_is_ahead_stays_local_until_it_is_rebased(self):
        origin = Path(self._tmp.name) / "origin.git"
        git(Path(self._tmp.name), "init", "--bare", "-q", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        commit_changes(GitRepo(self.repo, TOKEN), "Initial\n", push=True)
        mirror = Path(self._tmp.name) / "mirror"
        shutil.copytree(self.repo, mirror)
        write_package(mirror, "other-core", "1.0.0")
        commit_changes(GitRepo(mirror, TOKEN), "Remote change\n", push=True)

        write_package(self.repo, "local-core", "1.0.0")
        with self.assertRaisesRegex(GitBehindError, "Lokal gespeichert"):
            commit_changes(GitRepo(self.repo, TOKEN), "Local change\n", push=True)
        status = local_status(GitRepo(self.repo, TOKEN), remote=True)
        self.assertEqual((status.ahead, status.behind, status.dirty), (1, 1, False))
        with self.assertRaisesRegex(GitSyncError, "weichen ab"):
            synchronize(GitRepo(self.repo, TOKEN))  # a fast-forward cannot keep the two sides

        rebase_onto_origin(GitRepo(self.repo, TOKEN))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), git(origin, "rev-parse", "main"))
        self.assertTrue((self.repo / "packages" / "other-core" / "module.yaml").is_file())
        self.assertTrue((self.repo / "packages" / "local-core" / "module.yaml").is_file())

    def test_materialize_rejects_missing_local_tag(self):
        with self.assertRaises(GitSyncError):
            materialize_release(
                self.project,
                GitRepo(self.repo, self.token),
                ReleaseRef("core-test", "1.0.0", "vpsmith/core-test/1.0.0"),
                authority="local",
            )

    def test_working_packages_read_from_project_repo(self):
        self.assertEqual([item.id for item in working_packages(self.repo)], ["core-test"])

    def test_release_hook_cannot_publish_changes_beyond_the_announced_bump(self):
        create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        playbook = self.repo / "packages/core-test/ansible/validate.yml"
        playbook.write_text("- hosts: managed\n  tasks: []\n# approved change\n")
        reviewed = commit_changes(GitRepo(self.repo, None), "Approved validation edit", push=False)
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\nimport subprocess\n"
            "p = Path('packages/core-test/ansible/apply.yml')\n"
            "p.write_text(p.read_text() + '# hook-generated change\\n')\n"
            "subprocess.run(['git', 'add', str(p)], check=True)\n"
        )
        hook.chmod(0o700)
        with self.assertRaisesRegex(GitSyncError, "hooks changed the reviewed release"):
            create_release(
                ReleaseSource(GitRepo(self.repo, None), remote=False),
                "core-test",
                expected_commit=reviewed,
                release_version="1.0.1",
            )
        self.assert_not_released(reviewed)
        self.assert_clean_checkout()

    def test_export_attributes_cannot_change_materialized_release(self):
        root = self.repo / "packages/core-test"
        (root / "settings.txt").write_bytes(b"approved\r\n\x00binary\xff\n")
        (root / "ansible/apply.yml").write_text("- hosts: managed\n  tasks: []\n# $Format:%H$\n")
        for source in (self.repo / ".gitattributes", self.repo / ".git/info/attributes"):
            for attribute, pattern in (
                ("export-ignore", "packages/core-test/settings.txt"),
                ("export-subst", "packages/core-test/ansible/apply.yml"),
            ):
                with self.subTest(source=source.name, attribute=attribute):
                    source.write_text(f"{pattern} {attribute}\n")
                    package, tag = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
                    with self.assertRaisesRegex(GitSyncError, "Git export changed"):
                        materialize_release(
                            self.project,
                            GitRepo(self.repo, None),
                            ReleaseRef(package.id, package.version, tag),
                            authority="local",
                        )
                    self.assertFalse((self.project / "releases" / package.id / package.version).exists())
            source.unlink()
        package, tag = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        materialized = materialize_release(
            self.project, GitRepo(self.repo, None), ReleaseRef(package.id, package.version, tag), authority="local"
        )
        self.assertEqual((materialized.path / "settings.txt").read_bytes(), (root / "settings.txt").read_bytes())

    def test_materialization_preserves_relative_links_and_executable_files(self):
        root = self.repo / "packages/core-test"
        (root / "helper.sh").write_text("#!/bin/sh\nexit 0\n")
        (root / "helper.sh").chmod(0o755)
        (root / "helper-link").symlink_to("helper.sh")
        package, tag = create_release(ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test")
        materialized = materialize_release(
            self.project, GitRepo(self.repo, None), ReleaseRef(package.id, package.version, tag), authority="local"
        )
        self.assertTrue((materialized.path / "helper-link").is_symlink())
        self.assertEqual(os.readlink(materialized.path / "helper-link"), "helper.sh")
        self.assertTrue((materialized.path / "helper.sh").stat().st_mode & 0o100)

    def test_version_bump_preserves_other_yaml_content(self):
        manifest = self.repo / "packages/core-test/module.yaml"
        original = manifest.read_text()
        for version_field in ('"version": "1.0.0" # keep', "'version': 1.0.0 # keep", "version: |-\n  1.0.0"):
            with self.subTest(field=version_field):
                manifest.write_bytes(original.replace("version: 1.0.0", version_field).replace("\n", "\r\n").encode())
                reviewed = commit_changes(GitRepo(self.repo, None), "Approved manifest style", push=False)
                package, tag = create_release(
                    ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test", expected_commit=reviewed
                )
                if package.version == "1.0.0":
                    (self.repo / "packages/core-test/ansible/validate.yml").write_text(
                        "- hosts: managed\n  tasks: []\n"
                    )
                    reviewed = commit_changes(GitRepo(self.repo, None), "Approved validation", push=False)
                    package, tag = create_release(
                        ReleaseSource(GitRepo(self.repo, None), remote=False), "core-test", expected_commit=reviewed
                    )
                self.assertEqual(git(self.repo, "diff", "--name-only", reviewed, tag), "packages/core-test/module.yaml")
                self.assertIn(b"\r\n", manifest.read_bytes())
                self.assertEqual(yaml.safe_load(manifest.read_bytes())["version"], package.version)
                if "# keep" in version_field:
                    self.assertIn(b"# keep", manifest.read_bytes())

    def test_relative_workspace_clones_to_exact_destination(self):
        commit_changes(GitRepo(self.repo, None), "Initial", push=False)
        workspace = Path(os.path.relpath(self.project / "workspace with spaces"))

        def local_transport(argv, **kwargs):
            from vpsmith.platform.tools import run

            argv = list(argv)
            if "clone" in argv:
                self.assertEqual(argv[-2], "https://github.com/example/repo.git")
                argv[-2] = str(self.repo)
            return run(argv, **kwargs)

        destination = clone_repository(GitRepo(workspace, "synthetic-token", local_transport), "example", "repo")
        self.assertEqual(destination, workspace.resolve() / "repo")
        self.assertTrue((destination / ".git").is_dir())
        self.assertEqual(git(destination, "config", "user.name"), "VPSmith Studio")


if __name__ == "__main__":
    unittest.main()
