"""The editor of the edit page: the views below `/editor`. `routes_packages` adds them to the blueprint `packages`.

The script of the edit page loads and saves the files of a package, and it gets the documentation of Ansible modules.
"""

import re
from pathlib import Path

from flask import Response, abort, jsonify, redirect, request

from vpsmith.platform.gitsync import (
    GitBehindError,
    GitRepo,
    GitSyncError,
    commit_changes,
    diff_file,
    file_at_commit,
    file_history,
    head_commit,
    local_status,
)
from vpsmith.platform.tools import run

from .common import persist_project, workspace
from .i18n import translated
from .package_files import editable_path, package_root

ANSIBLE_NAME = re.compile(r"^[A-Za-z0-9_.]+$")


def editor(package_id: str, relative: str):
    """A file as JSON: its content, its commits (`history`) or the content of an earlier commit (`revision`)."""
    if request.args.get("format") != "json":
        return redirect(f"/packages/{package_id}/edit?file={relative}")
    path = editable_path(package_root(package_id), relative)
    revision = request.args.get("revision", "").lower()
    if revision:
        payload = _revision(path, revision, f"packages/{package_id}/{relative}")
    elif request.args.get("history"):
        revisions = file_history(*_in_repository(path))
        payload = {
            "history": [
                {"commit": item.commit, "committed_at": item.committed_at, "subject": item.subject}
                for item in revisions
            ]
        }
    else:
        payload = {"content": path.read_text(encoding="utf-8")}
    response = jsonify(payload)
    response.cache_control.no_store = True
    return response


def _in_repository(path: Path) -> tuple[GitRepo, str]:
    """The repository and the path of the file in the repository."""
    ws = workspace()
    repo, token = ws.repo, ws.token
    return GitRepo(repo, token), path.relative_to(repo).as_posix()


def _revision(path: Path, revision: str, pathspec: str) -> dict:
    """The content of the file at one of its commits, and the diff from this content to the last commit."""
    git_repo, repo_path = _in_repository(path)
    if revision not in {item.commit for item in file_history(git_repo, repo_path)}:
        abort(404, "file revision not found")
    head = head_commit(git_repo)
    if head is None:
        abort(404, "saved file revision not found")
    return {
        "commit": revision[:12],
        "head": head[:12],
        "content": file_at_commit(git_repo, revision, repo_path),
        "diff": diff_file(git_repo, revision, head, pathspec),
    }


def save_editor(package_id: str, relative: str):
    """Save one file as a commit, and push the commit in GitHub mode.

    Content that did not change gives no commit if the repository has no other change without a commit.
    The script of the edit page gets JSON. A form that a browser sends without the script goes back to the edit page.
    """
    path, ws = editable_path(package_root(package_id), relative), workspace()
    stored = path.read_bytes().decode("utf-8", errors="replace")
    content = request.form.get("content", "")
    if "\r\n" not in stored:
        # Browsers send the text of a textarea with CRLF. Keep the LF line ends of the file.
        content = content.replace("\r\n", "\n")
    as_json, page = request.form.get("format") == "json", f"/packages/{package_id}/edit?file={relative}"
    if content == stored and not local_status(GitRepo(ws.repo, ws.token), remote=False).dirty:
        return jsonify({"unchanged": True}) if as_json else redirect(page)
    path.write_bytes(content.encode("utf-8"))
    try:
        commit = commit_changes(GitRepo(ws.repo, ws.token), f"Edit {package_id}/{relative}\n", push=ws.remote)
    except GitSyncError as exc:
        persist_project()
        behind = isinstance(exc, GitBehindError)
        if as_json:
            return jsonify({"error": translated(str(exc)), "behind": behind, "saved": True}), 400
        return redirect(f"{page}&git={'behind' if behind else 'failed'}")
    persist_project()
    if as_json:
        return jsonify({"commit": commit[:12], "pushed": ws.remote})
    return redirect(f"{page}&done=saved&commit={commit[:12]}")


def ansible_documentation():
    """The documentation of one Ansible module, or the names of all modules, for the help in the editor."""
    module = request.args.get("module", "")
    return _module_documentation(module) if module else _module_names()


def _module_documentation(module: str) -> Response:
    if not ANSIBLE_NAME.fullmatch(module):
        abort(400, "invalid Ansible module name")
    completed = run(["ansible-doc", "-t", "module", "-j", module])
    if completed.returncode != 0:
        abort(404, "Ansible module documentation not found")
    return Response(completed.stdout, mimetype="application/json")


def _module_names() -> Response:
    completed = run(["ansible-doc", "-t", "module", "-l"])
    if completed.returncode != 0:
        abort(500, "could not load Ansible module list")
    return jsonify({"modules": [line.split()[0] for line in completed.stdout.splitlines() if line.strip()]})
