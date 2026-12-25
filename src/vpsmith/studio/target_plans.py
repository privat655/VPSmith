"""The plans that change the connection to the target: a host-key reset, a new SSH key and a new server."""

from flask import abort, redirect, request

from vpsmith.platform import workflows
from vpsmith.platform.ansible import AnsibleError, AnsibleTarget, known_host_fingerprint, reset_known_host
from vpsmith.platform.bootstrap import BootstrapError
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.history import record_action
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.overview import last_data
from vpsmith.platform.workspace import Workspace

from .common import containers, persist_project, start_stream


def bootstrapped(ws: Workspace) -> bool:
    target = ws.state.target
    return target is not None and target.bootstrap_complete


def address(connection: AnsibleTarget) -> list:
    """The host, the user and the port of a connection, as a signed plan keeps them."""
    return [connection.host, connection.user, connection.port]


def project_public_key(ws: Workspace) -> str:
    return (ws.path / "ssh" / "id_ed25519.pub").read_text(encoding="utf-8").strip()


def known_fingerprint(ws: Workspace) -> str | None:
    try:
        return known_host_fingerprint(ws.path, ws.target)
    except (AnsibleError, OSError):
        return None


def restored_data(ws: Workspace) -> list[tuple]:
    """The installed packages, each with the safety point that a rebuild restores: its last data (`last_data`)."""
    snapshots = ws.backups(with_target=False).snapshots()
    return [
        (ref, last_data([entry for entry in snapshots if entry.info and entry.info.package_id == ref.id]))
        for ref in ws.installed
    ]


def confirm_host_key_reset(ws: Workspace, _payload: dict):
    """Forget the host key of the target. The next contact accepts the new host key."""
    if request.form.get("confirmed") != "yes":
        abort(400, "host-key reset confirmation is required")
    target = ws.target
    reset_known_host(ws.path, target)
    text = f"Host-Key von {target.host}:{target.port} vergessen; der nächste Kontakt nimmt den neuen an.\n"
    record_action(ws.path, "host-key-reset", text)
    persist_project()
    return redirect("/settings?done=host-key-reset")


def confirm_retarget(ws: Workspace, payload: dict):
    """Move to the same server under a new connection, or set a new server.

    The target must be the same as in the plan.
    """
    same_server = payload.get("same_server", False)
    if request.form.get("confirmed") != "yes":
        abort(
            400,
            "Bestätige, dass es derselbe Server ist."
            if same_server
            else "Bestätige, dass dieses Projekt den bisherigen VPS nicht mehr verwaltet.",
        )
    current = ws.target
    if not bootstrapped(ws) or address(current) != payload["from"]:
        abort(409, "Das Ziel hat sich seit dem Plan geändert. Erstelle den Plan neu.")
    connection = AnsibleTarget(*payload["to"])
    if same_server:
        return start_stream(
            "Verbindung wechseln (gleicher Server)",
            lambda emit: workflows.move_connection(ws, connection, emit),
            operation="move-connection",
        )
    return _new_server(ws, current, connection)


def _new_server(ws: Workspace, current: AnsibleTarget, new: AnsibleTarget):
    """Set the new server. Studio forgets the host keys and makes the Cloud-init again (`Workspace.retarget`)."""
    try:
        ws.retarget(new)
    except (BootstrapError, GitSyncError, PackageError) as exc:
        abort(409, f"Cloud-init ließ sich aus der installierten Core-Freigabe nicht erzeugen: {exc}")
    text = (
        f"Neuer Server: {current.user}@{current.host}:{current.port} → {new.user}@{new.host}:{new.port}. "
        "Host-Keys beider Adressen vergessen, Cloud-init neu erzeugt, Bootstrap zurückgesetzt.\n"
    )
    record_action(ws.path, "retarget", text)
    persist_project()
    return redirect("/setup?done=retarget")


def confirm_ssh_key(ws: Workspace, payload: dict):
    """Start the change to a new SSH key. The target and the key must be the same as in the plan."""
    if request.form.get("confirmed") != "yes":
        abort(400, "ssh key rotation confirmation is required")
    if address(ws.target) != payload["target"] or project_public_key(ws) != payload["key"]:
        abort(409, "Ziel oder SSH-Schlüssel haben sich seit dem Plan geändert. Erstelle den Plan neu.")
    store = containers()
    opened = store.current
    return start_stream(
        "SSH-Schlüssel erneuern",
        lambda emit: workflows.rotate_ssh_key(ws, emit, seal=lambda: store.persist(opened)),
        operation="ssh-key-rotate",
    )


# The confirmation of each plan of the connection, by its operation.
TARGET_CONFIRMATIONS = {
    "host-key-reset": confirm_host_key_reset,
    "retarget": confirm_retarget,
    "ssh-key-rotate": confirm_ssh_key,
}
