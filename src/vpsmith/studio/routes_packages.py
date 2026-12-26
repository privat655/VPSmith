from flask import Blueprint, Response, abort, redirect, render_template, request

from vpsmith.platform.gitsync import (
    GitRepo,
    GitSyncError,
    adopt_origin,
    diff_refs,
    local_status,
    rebase_onto_origin,
    synchronize,
    unpublished_patch,
)
from vpsmith.platform.history import read_history, record_action
from vpsmith.platform.manifest import (
    SEGMENT,
    PackageError,
    adopt_example,
    load_package,
    required_files,
    scan_packages,
)

from .common import FormError, containers, form_page, persist_project, workspace
from .drafts import make_version, read_draft
from .examples import example, examples
from .i18n import _
from .overview_page import package_rows
from .package_editor import ansible_documentation, editor, save_editor
from .package_files import (
    SCAFFOLDS,
    TEXT_SUFFIXES,
    checked_package,
    contained_file,
    package_root,
    write_scaffold,
)
from .package_pages import file_list, file_tree, package_view, selected_file, shown_package
from .package_plans import rollout_page, version_page
from .package_sync import commit_redirect, github_workspace, head_after, sync_destination, synced
from .plans import read_plan

bp = Blueprint("packages", __name__)


@form_page("packages.create_package", "packages.rebase_project", "packages.adopt_github_state")
@bp.get("/packages")
def packages_page():
    ws = workspace()
    if not ws.connected:
        return render_template("packages.html", source_connected=False)
    repo, token, remote = ws.repo, ws.token, ws.remote
    valid, invalid = scan_packages(repo / "packages")
    try:
        git, git_error = local_status(GitRepo(repo, token), remote=remote), None
    except GitSyncError as exc:
        git, git_error = None, str(exc)
    present = {package.id for package in valid}
    return render_template(
        "packages.html",
        source_connected=True,
        remote=remote,
        rows=package_rows(ws, git, read_history(ws.path)),
        invalid=invalid,
        examples=[package for package in examples() if package.id not in present],
        git=git,
        git_error=git_error,
    )


@form_page("target.plan", "packages.release_plan")
@bp.get("/packages/<package_id>")
def package_page(package_id: str, **_plan_args):
    ws = workspace()
    if not ws.connected:
        return redirect("/packages")
    root = package_root(package_id, allow_missing=ws.installed_ref(package_id) is not None)
    package, broken = shown_package(ws, root, package_id)
    if package is None:
        return render_template("package.html", broken=broken, package_id=package_id, remote=ws.remote)
    try:
        git = local_status(GitRepo(ws.repo, ws.token), remote=ws.remote)
    except GitSyncError:
        git = None
    return render_template("package.html", **package_view(ws, package, broken, git))


@bp.get("/packages/<package_id>/edit")
def package_edit_page(package_id: str):
    ws = workspace()
    if not ws.connected:
        return redirect("/packages")
    root = package_root(package_id)
    files = file_list(root)
    editor_file, editor_content = selected_file(root, files)
    package, broken = checked_package(root, package_id)
    required = required_files(package.kind if package else None)
    return render_template(
        "package_edit.html",
        broken=broken,
        package=package,
        package_id=package_id,
        files=files,
        file_tree=file_tree(root, files, required),
        required=required,
        remote=ws.remote,
        editor_file=editor_file,
        editor_content=editor_content,
        git_failed=request.args.get("git") == "failed",
        git_behind=request.args.get("git") == "behind",
    )


@bp.post("/packages/create")
def create_package():
    package_id, kind = _scaffold_form()
    root = workspace().require_repository() / "packages" / package_id
    if root.exists():
        raise FormError(_("Ein Package {id} existiert bereits.", id=package_id), "create", "package_id")
    write_scaffold(root, package_id, kind)
    return commit_redirect(f"Create {package_id} scaffold\n", f"/packages/{package_id}/edit", "created")


def _scaffold_form() -> tuple[str, str]:
    """The id and the `kind` of the new package. A value that is not correct rejects the form."""
    package_id = request.form.get("package_id", "").strip()
    kind = request.form.get("kind", "")
    if not SEGMENT.fullmatch(package_id) or package_id in {".", ".."}:
        raise FormError(_("Erlaubt sind Buchstaben, Ziffern, Punkt, Binde- und Unterstrich."), "create", "package_id")
    if kind not in SCAFFOLDS:
        raise FormError(_("Bitte auswählen: {field}", field=_("Typ")), "create", "kind")
    return package_id, kind


@bp.get("/packages/adopt/<example_id>")
def adopt_preview(example_id: str):
    source = example(example_id)
    if source is None:
        abort(404, "unknown package example")
    files = [(name, (source.path / name).read_text(encoding="utf-8")) for name in file_list(source.path)]
    return render_template("adopt_preview.html", package=source, files=files)


@bp.post("/project/examples/adopt")
def adopt_package_example():
    source = example(request.form.get("package_id", ""))
    if source is None:
        abort(400, "unknown package example")
    package = adopt_example(source.path, workspace().require_repository())
    return commit_redirect(f"Adopt {package.id} example\n", f"/packages/{package.id}/edit", "adopted")


@bp.post("/packages/<package_id>/files/create")
def create_package_file(package_id: str):
    relative = request.form.get("path", "").strip().strip("/")
    path = contained_file(package_root(package_id), relative)
    if path.suffix not in TEXT_SUFFIXES:
        abort(400, "unsupported file suffix")
    if path.exists():
        abort(409, "file already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return commit_redirect(
        f"Create {package_id}/{relative}\n", f"/packages/{package_id}/edit?file={relative}", "file-created"
    )


@bp.post("/packages/<package_id>/files/delete")
def delete_package_file(package_id: str):
    relative = request.form.get("path", "").strip()
    root = package_root(package_id)
    path = contained_file(root, relative)
    if not path.is_file() or path.is_symlink():
        abort(404, "file not found")
    try:
        kind = load_package(root).kind
    except (PackageError, OSError):
        kind = None
    if relative in required_files(kind):
        abort(409, "required files cannot be deleted")
    path.unlink()
    return commit_redirect(f"Delete {package_id}/{relative}\n", f"/packages/{package_id}/edit", "file-deleted")


@bp.get("/packages/<package_id>/release-diff")
def release_diff(package_id: str):
    ws = workspace()
    releases = dict(ws.releases(package_id))
    old_version, new_version = request.args.get("old", ""), request.args.get("new", "")
    # Without `old`, the diff shows all the files of the new release.
    if old_version not in {"", *releases} or new_version not in releases:
        abort(404, "release version not found")
    diff = diff_refs(GitRepo(ws.repo, ws.token), releases.get(old_version), releases[new_version], package_id)
    return render_template(
        "release_diff.html",
        package_id=package_id,
        old_version=old_version,
        new_version=new_version,
        diff=diff,
    )


@bp.post("/project/sync")
def sync_project():
    destination, ws = sync_destination("/target"), github_workspace()
    synchronize(GitRepo(ws.require_repository(), ws.token))
    return synced(destination, "synced")


@bp.post("/project/sync/rebase")
def rebase_project():
    """Set the local commits GitHub lacks on top of its state, on request; a real conflict changes nothing."""
    destination, ws = sync_destination("/packages"), github_workspace()
    head = head_after(ws, rebase_onto_origin)
    record_action(ws.path, "git-rebase", f"Put the local commits on top of GitHub and pushed them; now at {head}.\n")
    return synced(destination, "rebased")


@bp.get("/project/sync/unpublished.patch")
def unpublished_commits():
    """The local commits GitHub lacks, as a patch to keep before they are discarded."""
    ws = github_workspace()
    name = f"{containers().current.name}-local-commits.patch"
    return Response(
        unpublished_patch(GitRepo(ws.require_repository(), ws.token)),
        mimetype="text/x-patch",
        headers={"Content-Disposition": f"attachment; filename={name}"},
    )


@bp.post("/project/sync/adopt")
def adopt_github_state():
    """Take GitHub's state and discard the local commits it lacks, after an explicit confirmation."""
    if request.form.get("confirm") != "yes":
        raise FormError(_("Bestätige, dass deine lokalen Commits verworfen werden."), "sync", "confirm")
    ws = github_workspace()
    head = head_after(ws, adopt_origin)
    record_action(ws.path, "git-adopt", f"Took the GitHub state and discarded the local commits; now at {head}.\n")
    return synced("/packages", "github-adopted")


@bp.post("/project/push")
def push_project():
    if not workspace().remote:
        abort(409, "local Git has no remote source to push")
    package_id = request.form.get("package_id", "")
    if package_id:
        package_root(package_id)
    return commit_redirect(
        "Push pending Studio changes\n", f"/packages/{package_id}" if package_id else "/packages", "pushed"
    )


@bp.post("/project/release/<package_id>/plan")
def release_plan(package_id: str):
    """The review of the draft. The confirmation also installs it if the target can take it now.

    The first install needs the values of the form on the package page. Without them, the review makes only the version.
    """
    ws = workspace()
    draft = read_draft(ws, package_id)
    if draft is None:
        return redirect(f"/packages/{package_id}?done=unchanged")
    git = local_status(GitRepo(ws.repo, ws.token), remote=ws.remote)
    status = ws.package_status(draft.package, ws.status_context(git, read_history(ws.path)))
    has_values = status.ref is not None or "form_name" in request.form
    page = rollout_page if status.draft_inputs is not None and has_values else version_page
    return render_template("review.html", **page(draft))


@bp.post("/project/release/confirm")
def release_confirm():
    payload = read_plan(request.form.get("plan_token", ""), {"release"})
    if request.form.get("confirmed") != "yes":
        abort(400, "release confirmation is required")
    ws = workspace()
    package = make_version(ws, payload["package_id"], version=payload["version"], commit=payload["commit"])
    persist_project()
    # The first version of a Core belongs to the setup, which goes on with the server.
    page = "/setup" if package.kind == "core" and ws.state.target is None else f"/packages/{package.id}"
    return redirect(f"{page}?done=released&version={package.version}")


# The views of the editor are in `package_editor`.
bp.get("/editor/<package_id>/<path:relative>")(editor)
bp.post("/editor/<package_id>/<path:relative>")(save_editor)
bp.get("/editor/ansible-doc")(ansible_documentation)
