import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vpsmith.platform import gitsync
from vpsmith.platform.gitsync import (
    FileRevision,
    GitBehindError,
    GitRepo,
    GitStatus,
    GitSyncError,
    archive_tag,
    clone_repository,
    commit_changes,
    create_tag,
    diff_file,
    diff_refs,
    fetch_status,
    file_at_commit,
    file_history,
    head_commit,
    initialize_repository,
    list_remote_tags,
    local_status,
    resolve_remote_tag,
    synchronize,
    verify_repository_access,
)

TOKEN = "synthetic-github-token-123456"
GIT = list(gitsync._GIT)
GITHUB_GIT = [*GIT, "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
COMMIT = "a" * 40


class FakeExecute:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.timeouts = []

    def __call__(self, argv, *, options, timeout=None):
        self.timeouts.append(timeout)
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": options.cwd,
                "env": options.env,
                "input_text": options.input_text,
            }
        )
        if not self.responses:
            raise AssertionError(f"unexpected command: {argv}")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            response = response(argv, cwd=options.cwd, env=options.env, input_text=options.input_text)
        return subprocess.CompletedProcess(
            argv,
            response[0],
            stdout=response[1] if len(response) > 1 else "",
            stderr=response[2] if len(response) > 2 else "",
        )


def recorded(argv, cwd, env=gitsync.GIT_ENV):
    """The call that `FakeExecute` records for a command without input text."""
    return {"argv": argv, "cwd": cwd, "env": env, "input_text": None}


def status_sequence(branch="main", divergence="0\t0", dirty=""):
    ahead, behind = divergence.split()
    return [
        (
            0,
            (
                f"# branch.oid {COMMIT}\n# branch.head {branch}\n# branch.upstream origin/{branch}\n"
                f"# branch.ab +{ahead} -{behind}\n{dirty}"
            ),
        )
    ]


class GitSyncTests(unittest.TestCase):
    def assert_token_is_process_only(self, calls):
        for call in calls:
            self.assertEqual(call["env"], {**gitsync.GIT_ENV, "GH_TOKEN": TOKEN})
            self.assertNotIn(TOKEN, "\0".join(str(part) for part in call["argv"]))
            self.assertNotIn(TOKEN, "" if call["cwd"] is None else str(call["cwd"]))
            self.assertNotIn(TOKEN, call["input_text"] or "")
            if call["argv"][0] == "git":
                self.assertIn("credential.helper=!gh auth git-credential", call["argv"])

    def assert_no_github_auth(self, calls):
        for call in calls:
            self.assertEqual(call["env"], gitsync.GIT_ENV)
            self.assertNotEqual(call["argv"][0], "gh")
            self.assertNotIn("credential.helper=!gh auth git-credential", call["argv"])

    def assert_local_only(self, calls, *remote_words):
        """No command has one of the remote words or access to GitHub."""
        self.assertFalse(any(word in call["argv"] for call in calls for word in remote_words))
        self.assert_no_github_auth(calls)

    def assert_sanitized(self, error, *names):
        """The error message has each of the names, but not the token."""
        for name in names:
            self.assertIn(name, str(error))
        self.assertNotIn(TOKEN, str(error))

    def assert_calls(self, execute, expected):
        """The fake got exactly these calls and gave all of its responses."""
        self.assertEqual(execute.calls, expected)
        self.assertEqual(execute.responses, [])

    def test_initialize_repository_uses_main_identity_and_no_remote_or_github_auth(self):
        execute = FakeExecute([(0,), (0,), (0,)])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "working-copy"
            destination = initialize_repository(workspace, execute)

        self.assertEqual(destination, workspace / "repo")
        init = ["git", "init", "--initial-branch=main", "--object-format=sha1", "--ref-format=files", str(destination)]
        self.assert_calls(
            execute,
            [
                recorded(init, None),
                recorded([*GIT, "config", "user.name", "VPSmith Studio"], destination),
                recorded([*GIT, "config", "user.email", "vpsmith@localhost"], destination),
            ],
        )
        self.assert_local_only(execute.calls, "origin")

    def test_initialized_repository_keeps_its_format_whatever_git_defaults_to(self):
        # Git 3.0 plans SHA-256 and reftable for new repositories; B2 import accepts only this layout.
        defaults = {"GIT_DEFAULT_HASH": "sha256", "GIT_DEFAULT_REF_FORMAT": "reftable"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, defaults):
            repo = initialize_repository(Path(tmp) / "working-copy")
            formats = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--show-object-format", "--show-ref-format"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.split()
            self.assertTrue((repo / ".git" / "refs" / "heads").is_dir())
        self.assertEqual(formats, ["sha1", "files"])

    def test_initialize_repository_removes_repository_when_identity_setup_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "working-copy"
            destination = workspace / "repo"

            def successful_init(argv, **_kwargs):
                destination.mkdir(parents=True)
                return (0,)

            execute = FakeExecute([successful_init, (1, "", "failed")])
            with self.assertRaisesRegex(GitSyncError, "Git identity configuration"):
                initialize_repository(workspace, execute)

            self.assertFalse(destination.exists())

        self.assert_no_github_auth(execute.calls)

    def test_repository_access_requires_private_write_permission(self):
        execute = FakeExecute([(0, "PRIVATE WRITE\n")])
        verify_repository_access("owner", "repo", TOKEN, execute)
        self.assert_token_is_process_only(execute.calls)
        for output in ("PUBLIC WRITE\n", "PRIVATE READ\n", "garbage\n"):
            with self.subTest(output=output), self.assertRaises(GitSyncError):
                verify_repository_access("owner", "repo", TOKEN, FakeExecute([(0, output)]))

    def test_clone_uses_isolated_git_auth_with_https_remote_and_identity(self):
        execute = FakeExecute([(0,), (0,), (0,)])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "working-copy"
            destination = clone_repository(GitRepo(workspace, TOKEN, execute), "example-user", "packages")

        self.assertEqual(destination, workspace / "repo")
        env = {**gitsync.GIT_ENV, "GH_TOKEN": TOKEN}
        clone = [*GITHUB_GIT, "clone", "https://github.com/example-user/packages.git", str(destination)]
        self.assert_calls(
            execute,
            [
                recorded(clone, workspace, env),
                recorded([*GITHUB_GIT, "config", "user.name", "VPSmith Studio"], destination, env),
                recorded([*GITHUB_GIT, "config", "user.email", "vpsmith@localhost"], destination, env),
            ],
        )
        self.assert_token_is_process_only(execute.calls)
        remote_url = execute.calls[0]["argv"][-2]
        self.assertTrue(remote_url.startswith("https://github.com/"))
        self.assertNotIn("@github.com", remote_url)

    def test_clone_rejects_unsafe_github_path_segments_without_execution(self):
        invalid = [
            ("", "repo"),
            ("-owner", "repo"),
            ("owner--name", "repo"),
            ("owner/name", "repo"),
            ("owner", ""),
            ("owner", "../repo"),
            ("owner", "repo/name"),
            ("owner", "repo?token=value"),
        ]
        for username, repository in invalid:
            with self.subTest(username=username, repository=repository):
                execute = FakeExecute([])
                with self.assertRaises(GitSyncError):
                    clone_repository(GitRepo(Path("workspace"), TOKEN, execute), username, repository)
                self.assertEqual(execute.calls, [])

    def test_clone_failure_has_clear_sanitized_error_and_no_process_output(self):
        execute = FakeExecute([(7, f"stdout {TOKEN}", f"private diagnostic {TOKEN}")])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(GitSyncError) as raised:
            clone_repository(GitRepo(Path(tmp) / "working-copy", TOKEN, execute), "owner", "repo")

        self.assert_sanitized(raised.exception, "GitHub repository clone", "exit code 7")
        self.assertNotIn("private diagnostic", str(raised.exception))
        self.assert_token_is_process_only(execute.calls)

    def test_process_start_failure_does_not_leak_exception_detail(self):
        execute = FakeExecute([OSError(f"could not execute with {TOKEN}")])
        with self.assertRaises(GitSyncError) as raised:
            fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assert_sanitized(raised.exception, "Git fetch")
        self.assertIsNone(raised.exception.__cause__)
        self.assert_token_is_process_only(execute.calls)

    def test_commit_while_github_is_ahead_commits_locally_and_holds_the_push(self):
        execute = FakeExecute([(0,), *status_sequence(divergence="0\t2"), (0,), (1,), (0,)])

        with self.assertRaises(GitBehindError) as raised:
            commit_changes(GitRepo(Path("project-repo"), TOKEN, execute), "Held commit", push=True)

        self.assertIn("Lokal gespeichert", str(raised.exception))
        self.assertEqual(
            [call["argv"][len(GITHUB_GIT) :] for call in execute.calls],
            [
                ["fetch", "origin"],
                ["status", "--porcelain=v2", "--branch"],
                ["add", "--all"],
                ["diff", "--cached", "--quiet", "--exit-code"],
                ["commit", "--file=-"],
            ],
        )  # committed, never pushed: Studio does not merge
        self.assertEqual(execute.responses, [])

    def test_commit_stages_commits_through_stdin_pushes_and_returns_head(self):
        execute = FakeExecute([(0,), *status_sequence(), (0,), (1,), (0,), (0,), (0, "abc123\n")])
        repo = Path("project-repo")

        commit = commit_changes(GitRepo(repo, TOKEN, execute), "Save package changes", push=True)

        self.assertEqual(commit, "abc123")
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GITHUB_GIT, "fetch", "origin"],
                [*GITHUB_GIT, "status", "--porcelain=v2", "--branch"],
                [*GITHUB_GIT, "add", "--all"],
                [*GITHUB_GIT, "diff", "--cached", "--quiet", "--exit-code"],
                [*GITHUB_GIT, "commit", "--file=-"],
                [*GITHUB_GIT, "push", "origin", "HEAD"],
                [*GITHUB_GIT, "rev-parse", "HEAD"],
            ],
        )
        self.assertEqual(
            [call["input_text"] for call in execute.calls],
            [None, None, None, None, "Save package changes", None, None],
        )
        self.assertEqual(execute.responses, [])
        self.assert_token_is_process_only(execute.calls)

    def test_push_failure_is_sanitized_and_does_not_discard_local_commit(self):
        execute = FakeExecute([(0,), *status_sequence(), (0,), (1,), (0,), (1, "", f"non-fast-forward {TOKEN}")])

        with self.assertRaises(GitSyncError) as raised:
            commit_changes(GitRepo(Path("repo"), TOKEN, execute), "Local commit", push=True)

        self.assert_sanitized(raised.exception, "Git push", "exit code 1")
        self.assertEqual(len(execute.calls), 6)
        self.assertEqual(execute.responses, [])
        self.assert_token_is_process_only(execute.calls)

    def test_fetch_failure_still_creates_local_commit(self):
        execute = FakeExecute([(1, "", "offline"), (0,), (1,), (0,)])

        with self.assertRaisesRegex(GitSyncError, "committed locally"):
            commit_changes(GitRepo(Path("repo"), TOKEN, execute), "Offline save", push=True)

        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GITHUB_GIT, "fetch", "origin"],
                [*GITHUB_GIT, "add", "--all"],
                [*GITHUB_GIT, "diff", "--cached", "--quiet", "--exit-code"],
                [*GITHUB_GIT, "commit", "--file=-"],
            ],
        )

    def test_commit_changes_without_push_uses_only_local_git_commands(self):
        execute = FakeExecute([(0,), (1,), (0,), (0, f"{COMMIT}\n")])

        commit = commit_changes(GitRepo(Path("repo"), None, execute), "Save local changes", push=False)

        self.assertEqual(commit, COMMIT)
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GIT, "add", "--all"],
                [*GIT, "diff", "--cached", "--quiet", "--exit-code"],
                [*GIT, "commit", "--file=-"],
                [*GIT, "rev-parse", "HEAD"],
            ],
        )
        self.assertEqual(
            [call["input_text"] for call in execute.calls],
            [None, None, "Save local changes", None],
        )
        self.assert_local_only(execute.calls, "fetch", "push")

    def test_fetch_status_reports_divergence_and_dirty_worktree(self):
        execute = FakeExecute([(0,), *status_sequence(divergence="2\t3", dirty="1 .M N... module.yaml\n")])
        repo = Path("repo")

        status = fetch_status(GitRepo(repo, TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=2, behind=3, dirty=True))
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GITHUB_GIT, "fetch", "--prune", "--tags", "origin"],
                [*GITHUB_GIT, "status", "--porcelain=v2", "--branch"],
            ],
        )
        self.assert_token_is_process_only(execute.calls)

    def test_fetch_status_reports_a_rejected_tag_update_but_fails_on_fatal_errors(self):
        # Exit 1: Git kept a local tag GitHub rewrote and updated everything else.
        status = fetch_status(GitRepo(Path("repo"), TOKEN, FakeExecute([(1,), *status_sequence(divergence="0\t2")])))
        self.assertEqual(status, GitStatus(branch="main", ahead=0, behind=2, dirty=False, tags_rejected=True))
        with self.assertRaisesRegex(GitSyncError, "Git fetch failed with exit code 128"):
            fetch_status(GitRepo(Path("repo"), TOKEN, FakeExecute([(128,)])))

    def test_only_github_calls_have_a_deadline_and_report_its_expiry(self):
        execute = FakeExecute([(0,), *status_sequence()])
        fetch_status(GitRepo(Path("repo"), TOKEN, execute))
        self.assertEqual(execute.timeouts, [gitsync.REMOTE_TIMEOUT, None])
        expired = subprocess.TimeoutExpired(["git", "fetch"], gitsync.REMOTE_TIMEOUT)
        with self.assertRaisesRegex(GitSyncError, f"Git fetch did not finish within {gitsync.REMOTE_TIMEOUT} s"):
            fetch_status(GitRepo(Path("repo"), TOKEN, FakeExecute([expired])))

    def test_the_informative_status_refresh_gives_up_earlier(self):
        execute = FakeExecute([(0,), *status_sequence()])
        fetch_status(GitRepo(Path("repo"), TOKEN, execute), timeout=gitsync.STATUS_TIMEOUT)
        self.assertEqual(execute.timeouts, [gitsync.STATUS_TIMEOUT, None])
        self.assertLess(gitsync.STATUS_TIMEOUT, gitsync.REMOTE_TIMEOUT)

    def test_local_status_returns_zero_divergence_without_origin(self):
        output = f"# branch.oid {COMMIT}\n# branch.head main\n1 .M N... module.yaml\n"
        execute = FakeExecute([(0, output)])

        status = local_status(GitRepo(Path("repo"), None, execute), remote=False)

        self.assertEqual(status, GitStatus(branch="main", ahead=0, behind=0, dirty=True))
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [[*GIT, "status", "--porcelain=v2", "--branch"]],
        )
        self.assert_local_only(execute.calls, "origin")

    def test_fetch_status_treats_unborn_branch_as_clean_start(self):
        execute = FakeExecute([(0,), (0, "# branch.oid (initial)\n# branch.head main\n? x\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=0, behind=0, dirty=True))

    def test_fetch_status_compares_origin_without_configured_upstream(self):
        local = f"# branch.oid {COMMIT}\n# branch.head main\n"
        execute = FakeExecute([(0,), (0, local), (0, "0\t2\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=0, behind=2, dirty=False))
        self.assertEqual(
            execute.calls[2]["argv"],
            [*GITHUB_GIT, "rev-list", "--left-right", "--count", "HEAD...origin/main"],
        )

    def test_fetch_status_counts_local_commits_without_origin_branch(self):
        local = f"# branch.oid {COMMIT}\n# branch.head main\n"
        execute = FakeExecute([(0,), (0, local), (128,), (0, "3\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=3, behind=0, dirty=False))

    def test_fetch_status_compares_current_origin_when_upstream_differs(self):
        local = f"# branch.oid {COMMIT}\n# branch.head main\n# branch.upstream origin/release\n# branch.ab +0 -0\n"
        execute = FakeExecute([(0,), (0, local), (0, "1\t2\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=1, behind=2, dirty=False))

    def test_fetch_status_falls_back_when_matching_upstream_is_stale(self):
        local = f"# branch.oid {COMMIT}\n# branch.head main\n# branch.upstream origin/main\n"
        execute = FakeExecute([(0,), (0, local), (128,), (0, "3\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=3, behind=0, dirty=False))

    def test_missing_current_origin_discards_unrelated_upstream_divergence(self):
        local = f"# branch.oid {COMMIT}\n# branch.head main\n# branch.upstream origin/release\n# branch.ab +0 -1\n"
        execute = FakeExecute([(0,), (0, local), (128,), (0, "1\n")])

        status = fetch_status(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=1, behind=0, dirty=False))

    def test_synchronize_fast_forwards_only_when_behind(self):
        execute = FakeExecute([(0,), *status_sequence(divergence="0\t2\n"), (0,), *status_sequence()])

        status = synchronize(GitRepo(Path("repo"), TOKEN, execute))

        self.assertEqual(status, GitStatus(branch="main", ahead=0, behind=0, dirty=False))
        commands = [call["argv"] for call in execute.calls]
        self.assertIn([*GITHUB_GIT, "pull", "--ff-only", "origin", "main"], commands)
        self.assertFalse(any("merge" in command for argv in commands for command in argv))
        self.assert_token_is_process_only(execute.calls)

    def test_synchronize_refuses_diverged_branches_without_merge(self):
        execute = FakeExecute([(0,), *status_sequence(divergence="2\t3\n")])

        with self.assertRaises(GitSyncError) as raised:
            synchronize(GitRepo(Path("repo"), TOKEN, execute))

        self.assertIn("weichen ab", str(raised.exception))
        self.assertFalse(any("pull" in argv for argv in [call["argv"] for call in execute.calls]))

    def test_list_remote_tags_parses_ls_remote_refs(self):
        execute = FakeExecute([(0, f"{COMMIT} refs/tags/vpsmith/app/1.0.0\n{COMMIT} refs/tags/vpsmith/app/1.1.0\n")])

        tags = list_remote_tags(GitRepo(Path("repo"), TOKEN, execute), "refs/tags/vpsmith/app/*")

        self.assertEqual(tags, ("vpsmith/app/1.0.0", "vpsmith/app/1.1.0"))
        self.assertEqual(
            execute.calls[0]["argv"],
            [*GITHUB_GIT, "ls-remote", "--tags", "--refs", "origin", "refs/tags/vpsmith/app/*"],
        )
        self.assert_token_is_process_only(execute.calls)

    def test_create_tag_rolls_back_local_tag_when_push_fails(self):
        execute = FakeExecute(
            [
                (0, ""),
                (0, ""),
                (0,),
                (1, "", f"push denied {TOKEN}"),
                (0,),
            ]
        )

        with self.assertRaises(GitSyncError) as raised:
            create_tag(GitRepo(Path("repo"), TOKEN, execute), "vpsmith/app/1.0.0", push=True)

        self.assert_sanitized(raised.exception, "Git release tag push")
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GITHUB_GIT, "ls-remote", "--tags", "--refs", "origin", "refs/tags/vpsmith/app/1.0.0"],
                [*GITHUB_GIT, "tag", "--list", "vpsmith/app/1.0.0", "--sort=version:refname"],
                [*GITHUB_GIT, "tag", "vpsmith/app/1.0.0"],
                [*GITHUB_GIT, "push", "origin", "vpsmith/app/1.0.0"],
                [*GITHUB_GIT, "tag", "--delete", "vpsmith/app/1.0.0"],
            ],
        )
        self.assert_token_is_process_only(execute.calls)

    def test_create_tag_refuses_existing_remote_tag(self):
        execute = FakeExecute([(0, f"{COMMIT} refs/tags/vpsmith/app/1.0.0\n"), (0, "")])

        with self.assertRaises(GitSyncError) as raised:
            create_tag(GitRepo(Path("repo"), TOKEN, execute), "vpsmith/app/1.0.0", push=True)

        self.assertIn("already exists", str(raised.exception))
        self.assertEqual(len(execute.calls), 2)

    def test_create_tag_without_push_uses_only_local_tags(self):
        execute = FakeExecute([(0, ""), (0,)])

        create_tag(GitRepo(Path("repo"), None, execute), "vpsmith/app/1.0.0", push=False)

        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GIT, "tag", "--list", "vpsmith/app/1.0.0", "--sort=version:refname"],
                [*GIT, "tag", "vpsmith/app/1.0.0"],
            ],
        )
        self.assert_local_only(execute.calls, "ls-remote", "push", "origin")

    def test_head_commit_returns_verified_sha(self):
        execute = FakeExecute([(0, f"{COMMIT}\n")])

        self.assertEqual(head_commit(GitRepo(Path("repo"), TOKEN, execute)), COMMIT)
        self.assertEqual(execute.calls[0]["argv"], [*GITHUB_GIT, "rev-parse", "--verify", "--quiet", "HEAD"])

    def test_file_history_reads_bounded_local_head_metadata(self):
        older = "b" * 40
        output = (
            f"{COMMIT}\x1f2026-09-02T12:00:00+02:00\x1fEdit app/module.yaml\x1e\n"
            f"{older}\x1f2026-09-01T11:00:00+02:00\x1fInitial package\x1e\n"
        )
        execute = FakeExecute([(0, f"{COMMIT}\n"), (0, output)])

        revisions = file_history(GitRepo(Path("repo"), None, execute), "packages/app/module.yaml")

        self.assertEqual(
            revisions,
            (
                FileRevision(COMMIT, "2026-09-02T12:00:00+02:00", "Edit app/module.yaml"),
                FileRevision(older, "2026-09-01T11:00:00+02:00", "Initial package"),
            ),
        )
        self.assertEqual(
            execute.calls[1]["argv"],
            [
                *GIT,
                "log",
                COMMIT,
                "--max-count=50",
                "--diff-filter=AM",
                "--format=%H%x1f%cI%x1f%s%x1e",
                "--",
                "packages/app/module.yaml",
            ],
        )
        self.assert_no_github_auth(execute.calls)

    def test_file_history_handles_unborn_head_and_rejects_unsafe_inputs(self):
        execute = FakeExecute([(1, "")])
        self.assertEqual(file_history(GitRepo(Path("repo"), None, execute), "packages/app/module.yaml"), ())
        for path in ("/packages/app/module.yaml", "packages/../module.yaml", "packages//module.yaml"):
            with self.subTest(path=path), self.assertRaises(GitSyncError):
                file_history(GitRepo(Path("repo"), None, FakeExecute([])), path)
        with self.assertRaises(GitSyncError):
            file_history(GitRepo(Path("repo"), None, FakeExecute([])), "packages/app/module.yaml", limit=0)

    def test_file_content_and_diff_are_scoped_to_one_path(self):
        older = "b" * 40
        content_execute = FakeExecute([(0, "old content\n")])
        self.assertEqual(
            file_at_commit(GitRepo(Path("repo"), None, content_execute), older, "packages/app/module.yaml"),
            "old content\n",
        )
        self.assertEqual(
            content_execute.calls[0]["argv"],
            [
                *GIT,
                "show",
                f"{older}:packages/app/module.yaml",
            ],
        )
        diff_execute = FakeExecute([(0, "file diff\n")])
        self.assertEqual(
            diff_file(GitRepo(Path("repo"), None, diff_execute), older, COMMIT, "packages/app/module.yaml"),
            "file diff\n",
        )
        self.assertEqual(diff_execute.calls[0]["argv"][-2:], ["--", "packages/app/module.yaml"])
        with self.assertRaises(GitSyncError):
            file_at_commit(GitRepo(Path("repo"), None, FakeExecute([])), "not-a-commit", "packages/app/module.yaml")

    def test_resolve_remote_tag_verifies_remote_and_local_commit(self):
        execute = FakeExecute(
            [
                (0, f"{COMMIT} refs/tags/vpsmith/app/1.0.0\n"),
                (0,),
                (0, f"{COMMIT}\n"),
            ]
        )

        commit = resolve_remote_tag(GitRepo(Path("repo"), TOKEN, execute), "vpsmith/app/1.0.0")

        self.assertEqual(commit, COMMIT)
        self.assertEqual(
            execute.calls[0]["argv"],
            [*GITHUB_GIT, "ls-remote", "--tags", "--refs", "origin", "refs/tags/vpsmith/app/1.0.0"],
        )
        self.assertEqual(
            execute.calls[1]["argv"],
            [*GITHUB_GIT, "fetch", "origin", "refs/tags/vpsmith/app/1.0.0:refs/tags/vpsmith/app/1.0.0"],
        )

    def test_resolve_remote_tag_rejects_unpublished_tag(self):
        execute = FakeExecute([(0, "")])

        with self.assertRaises(GitSyncError) as raised:
            resolve_remote_tag(GitRepo(Path("repo"), TOKEN, execute), "vpsmith/app/9.9.9")

        self.assertIn("not published", str(raised.exception))

    def test_archive_tag_falls_back_to_locally_resolved_commit(self):
        execute = FakeExecute([(0, f"{COMMIT}\n"), (0,)])

        commit = archive_tag(GitRepo(Path("repo"), None, execute), "vpsmith/app/1.0.0", "packages/app", "/tmp/out.tar")

        self.assertEqual(commit, COMMIT)
        self.assertEqual(
            [call["argv"] for call in execute.calls],
            [
                [*GIT, "rev-parse", "--verify", "vpsmith/app/1.0.0^{commit}"],
                [
                    *GIT,
                    "archive",
                    "--format=tar",
                    "--output=/tmp/out.tar",
                    COMMIT,
                    "packages/app",
                ],
            ],
        )
        self.assert_local_only(execute.calls, "origin")

    def test_diff_refs_diffs_against_empty_tree_for_first_release(self):
        empty_tree = "e" * 40
        execute = FakeExecute(
            [
                (0, f"{empty_tree}\n"),
                (0, "the-diff\n"),
            ]
        )

        output = diff_refs(GitRepo(Path("repo"), TOKEN, execute), None, COMMIT, "app")

        self.assertEqual(output, "the-diff\n")
        self.assertEqual(
            execute.calls[1]["argv"],
            [
                *GITHUB_GIT,
                "diff",
                "--no-ext-diff",
                "--unified=3",
                empty_tree,
                COMMIT,
                "--",
                "packages/app",
            ],
        )


if __name__ == "__main__":
    unittest.main()
