"""The commits and the GitHub sync of the repository of the project, for the views of the package pages."""

import re
from collections.abc import Callable

from flask import abort, redirect, request

from vpsmith.platform.gitsync import GitBehindError, GitRepo, GitStatus, GitSyncError, commit_changes, head_commit
from vpsmith.platform.workspace import Workspace

from .common import FormError, persist_project, workspace
from .package_files import FILE_PATH

SYNC_DESTINATION = re.compile(r"^/(target|packages(/[A-Za-z0-9][A-Za-z0-9._-]*(/edit)?)?)$")


def commit_redirect(message: str, destination: str, done: str):
    """Make a commit of the file change that Studio made, and push it in GitHub mode. The next page tells the result."""
    ws = workspace()
    try:
        commit_changes(GitRepo(ws.require_repository(), ws.token), message, push=ws.remote)
        marker = f"done={done}"
    except GitBehindError:
        marker = "git=behind"  # The commit is local. "Packages" lets the user rebase or take the state of GitHub.
    except GitSyncError:
        marker = "git=failed"
    persist_project()
    return redirect(destination + ("&" if "?" in destination else "?") + marker)


def sync_destination(default: str) -> str:
    destination = request.form.get("next", default)
    if not SYNC_DESTINATION.fullmatch(destination):
        abort(400, "invalid sync redirect target")
    return destination


def github_workspace() -> Workspace:
    ws = workspace()
    if not ws.remote:
        abort(409, "local Git has no remote source to synchronize")
    return ws


def head_after(ws: Workspace, move: Callable[[GitRepo], GitStatus]) -> str | None:
    """Move the branch with `move`, and give the new head. If `move` gives a Git error, the form "sync" shows it."""
    try:
        move(GitRepo(ws.require_repository(), ws.token))
    except GitSyncError as exc:
        raise FormError(str(exc), "sync") from None
    return head_commit(GitRepo(ws.require_repository(), ws.token))


def synced(destination: str, done: str):
    """Seal the project and go back to the page of the sync step, with the file that the page had open."""
    persist_project()
    file = request.form.get("file", "")
    return redirect(
        destination + (f"?file={file}&done={done}" if file and FILE_PATH.fullmatch(file) else f"?done={done}")
    )
