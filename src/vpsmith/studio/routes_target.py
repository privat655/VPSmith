import json
import re

from flask import (
    Blueprint,
    Response,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    stream_with_context,
)

from vpsmith.platform import workflows
from vpsmith.platform.bootstrap import public_key_fingerprint
from vpsmith.platform.gitsync import STATUS_TIMEOUT, GitRepo, GitSyncError, fetch_status, list_tags
from vpsmith.platform.history import read_history, runs
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.operations import OperationStreamError
from vpsmith.platform.overview import GitSummary, OverviewFacts, stations, summarize_git
from vpsmith.platform.tools import OUTPUT_LIMIT, TRUNCATED_OUTPUT

from .common import FormError, connection_form, containers, op_label, operation_registry, start_stream, workspace
from .overview_page import (
    b2_reminder,
    bootstrap_diagnosis,
    git_status,
    has_released_core,
    latest_releases,
    next_action_card,
    package_steps,
    snapshot_reminder,
)
from .package_plans import confirm_package, executable_release, plan_page
from .plans import read_plan, sign_plan
from .result_page import completion, result_view
from .target_plans import (
    TARGET_CONFIRMATIONS,
    address,
    bootstrapped,
    known_fingerprint,
    project_public_key,
    restored_data,
)

bp = Blueprint("target", __name__)
DIRECT = {"validate", "logs", "start", "stop", "restart"}
STRUCTURAL = {"apply", "remove", "host-key-reset", "retarget", "ssh-key-rotate"}
OPERATION_ID = re.compile(r"[0-9a-f]{32}")


@bp.get("/target")
def overview():
    ws = workspace()
    state, history = ws.state, read_history(ws.path)
    latest, git, steps = {}, GitSummary("unconnected"), {}
    if ws.connected:
        latest = latest_releases(ws)
        status, git = git_status(ws)
        steps = package_steps(ws, status, history)
    has_core = has_released_core(latest)
    snapshots = ws.backups(with_target=False).snapshots()
    health, card = next_action_card(OverviewFacts(state, git, history, latest, has_core, snapshots))
    bootstrap_attempts = [entry for entry in history if entry.get("operation") == "bootstrap"][-3:]
    return render_template(
        "overview.html",
        state=state,
        git=git,
        health=health,
        steps=steps,
        **card,
        stations_list=() if state.target and state.target.core and state.target.apps else stations(state, has_core),
        diagnosis=bootstrap_diagnosis(state.target, bootstrap_attempts),
        bootstrap_attempts=list(reversed(bootstrap_attempts)),
        b2_reminder=b2_reminder(ws),
        snapshot_reminder=snapshot_reminder(ws, history, snapshots),
    )


@bp.post("/project/github/status")
def github_status():
    ws = workspace()
    if not ws.remote:
        abort(409, "project does not use GitHub")
    tags_changed = False
    try:
        git_repo = GitRepo(ws.repo, ws.token)
        tags = list_tags(git_repo, "vpsmith/*")
        status = fetch_status(git_repo, timeout=STATUS_TIMEOUT)
        summary = summarize_git(status, None)
        # A release tag rewritten on GitHub stays local and counts as a changed release.
        tags_changed = status.tags_rejected or tags != list_tags(git_repo, "vpsmith/*")
    except GitSyncError:
        summary = GitSummary("unreachable")
    latest, history = latest_releases(ws), read_history(ws.path)
    # The card follows the fresh GitHub state, so it never contradicts the status beside it.
    facts = OverviewFacts(
        ws.state, summary, history, latest, has_released_core(latest), ws.backups(with_target=False).snapshots()
    )
    _health, card = next_action_card(facts)
    response = jsonify(
        kind=summary.kind,
        ahead=summary.ahead,
        behind=summary.behind,
        tags_changed=tags_changed,
        action_html=render_template("_next_action.html", **card),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/target/test")
def test_connection():
    ws = workspace()
    ws.require_target()
    return start_stream(
        "Verbindungstest", lambda emit: workflows.test_connection(ws, emit), operation="test-connection"
    )


@bp.post("/target/bootstrap")
def bootstrap_target():
    ws = workspace()
    target = ws.state.target
    if target is None:
        abort(409, "no target is configured")
    if target.bootstrap_complete:
        return redirect("/target")
    return start_stream("Bootstrap-Check", lambda emit: workflows.check_bootstrap(ws, emit), operation="bootstrap")


@bp.post("/target/<package_id>/<operation>")
def direct_operation(package_id: str, operation: str):
    if operation not in DIRECT:
        abort(400, "operation requires a plan")
    ws, package = workspace(), executable_release(package_id)
    ws.require_target()
    return start_stream(
        f"{op_label(operation)} {package.id}",
        lambda emit: workflows.direct_operation(ws, package, operation, emit),
        operation=operation,
        package=package,
    )


@bp.post("/target/validate-all")
def validate_all():
    ws = workspace()
    ws.require_target()
    packages, unavailable = [], []
    for ref in ws.installed:
        try:
            packages.append(ws.installed_release(ref.id))
        except (PackageError, GitSyncError):
            unavailable.append(ref.id)  # reported as not checkable; the other packages are still checked
    return start_stream(
        "Alle Packages prüfen",
        lambda emit: workflows.validate_all(ws, packages, emit, unavailable=tuple(unavailable)),
        operation="validate-all",
    )


@bp.post("/target/host-key-reset/plan")
def host_key_reset_plan():
    ws = workspace()
    return render_template(
        "host_key_plan.html",
        fingerprint=known_fingerprint(ws),
        plan_token=sign_plan({"operation": "host-key-reset"}),
    )


@bp.post("/target/ssh-key/plan")
def ssh_key_plan():
    ws = workspace()
    if not bootstrapped(ws):
        abort(409, "Den SSH-Schlüssel erneuerst du, sobald der Bootstrap-Check bestanden ist.")
    key, target = project_public_key(ws), ws.target
    return render_template(
        "ssh_key_plan.html",
        target=target,
        fingerprint=public_key_fingerprint(key),
        cloud_init=ws.cloud_init is not None,
        plan_token=sign_plan({"operation": "ssh-key-rotate", "key": key, "target": address(target)}),
    )


@bp.post("/target/retarget/plan")
def retarget_plan():
    """A new server, or the same server under a new connection: the plan names what stays and what follows."""
    ws = workspace()
    if not bootstrapped(ws):
        abort(409, "Vor dem ersten Bootstrap korrigierst du die Verbindung in der Einrichtung.")
    current, connection = ws.target, connection_form("retarget")
    same_server = request.form.get("change") == "same-server"
    return render_template(
        "retarget_plan.html",
        current=current,
        connection=connection,
        restored=restored_data(ws),
        same_server=same_server,
        fingerprint=known_fingerprint(ws),
        plan_token=sign_plan(
            {
                "operation": "retarget",
                "from": address(current),
                "to": address(connection),
                "same_server": same_server,
            }
        ),
    )


@bp.post("/target/<package_id>/plan/<operation>")
def plan(package_id: str, operation: str):
    return render_template("plan.html", **plan_page(package_id, operation, request.form.get("version")))


@bp.post("/target/confirm")
def confirm():
    token = request.form.get("plan_token", "")
    payload = read_plan(token, STRUCTURAL, consume=False)
    ws, operation = workspace(), payload["operation"]
    if operation == "remove" and request.form.get("destructive_confirmation") != f"REMOVE {payload['package_id']}":
        # A typo renders the remove plan again (freshly signed) with the confirmation field marked.
        g.form_error = FormError(f"Gib exakt REMOVE {payload['package_id']} ein.", "remove", "destructive_confirmation")
        return render_template("plan.html", **plan_page(payload["package_id"], "remove", payload["version"])), 400
    read_plan(token, STRUCTURAL)
    return TARGET_CONFIRMATIONS.get(operation, confirm_package)(ws, payload)


@bp.get("/operations/<operation_id>/events")
def operation_events(operation_id: str):
    operation = _operation(operation_id)

    def generate():
        try:
            for event in operation_registry().events(operation_id):
                opened = containers().current
                if opened is None or opened.session_id != operation.session_id:
                    return
                if event["type"] == "heartbeat":
                    yield ": keep-alive\n\n"
                elif event["type"] == "complete":
                    yield f"event: complete\ndata: {json.dumps(completion(operation_id, event))}\n\n"
                else:
                    yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
        except Exception:
            yield 'event: complete\ndata: {"status":"failed","error":"operation not found"}\n\n'

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


def _operation(operation_id: str):
    if not OPERATION_ID.fullmatch(operation_id):
        abort(404)
    try:
        operation = operation_registry().get(operation_id)
    except OperationStreamError:
        abort(404)
    opened = containers().current
    if opened is None or opened.session_id != operation.session_id:
        abort(404)
    return operation


@bp.get("/operations/<operation_id>")
def operation_live(operation_id: str):
    operation = _operation(operation_id)
    if operation.status not in {"pending", "running"}:
        return redirect(f"/operations/{operation_id}/result")
    return render_template("operation.html", operation=operation)


@bp.post("/operations/<operation_id>/cancel")
def cancel_operation(operation_id: str):
    """The one action allowed while a target operation runs: stop it, without a target rollback."""
    operation = _operation(operation_id)
    try:
        operation_registry().cancel(operation_id, session_id=operation.session_id)
    except OperationStreamError:
        pass  # already finished: the live view leads to the result
    return redirect(f"/operations/{operation_id}", code=303)


@bp.get("/operations/<operation_id>/result")
def operation_result(operation_id: str):
    operation = _operation(operation_id)
    if operation.status in {"pending", "running"}:
        return redirect(f"/operations/{operation_id}")
    return render_template(
        "operation_result.html", operation=operation, result=operation.result, view=result_view(operation)
    )


HISTORY_PAGE = 100  # actions per page of Aktivitäten, newest first


@bp.get("/history")
def history_page():
    package_filter = request.args.get("package", "").strip()
    entries = read_history(workspace().path)
    package_ids = sorted({entry.get("package_id", "") for entry in entries} - {"", "project"})
    rows = runs(entries)[::-1]
    if package_filter:  # a run of several packages ("Alle sichern") shows when one of its steps matches
        rows = [row for row in rows if package_filter in {item.get("package_id") for item in (row[0], *row[1])}]
    pages, requested = max(1, -(-len(rows) // HISTORY_PAGE)), request.args.get("seite", "")
    page = min(max(int(requested), 1), pages) if requested.isdigit() else 1
    return render_template(
        "history.html",
        rows=rows[(page - 1) * HISTORY_PAGE : page * HISTORY_PAGE],
        package_ids=package_ids,
        package_filter=package_filter,
        page=page,
        older=len(rows) > page * HISTORY_PAGE,
    )


@bp.get("/logs/<operation_id>")
def log_page(operation_id: str):
    if not OPERATION_ID.fullmatch(operation_id):
        abort(404)
    path = workspace().path / "logs" / f"{operation_id}.log"
    if not path.is_file():
        abort(404)
    if request.args.get("download") == "1":
        return send_file(path, as_attachment=True, download_name=path.name)
    offset = max(0, path.stat().st_size - OUTPUT_LIMIT)
    with path.open("rb") as handle:
        handle.seek(offset)
        content = handle.read(OUTPUT_LIMIT).decode("utf-8", errors="replace")
    return render_template(
        "log.html", operation_id=operation_id, content=(TRUNCATED_OUTPUT if offset else "") + content
    )
