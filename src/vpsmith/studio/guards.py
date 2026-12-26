"""The guards of each request: the Host, the access key, the origin of a POST, the project lock and the CSRF token."""

import hmac
import os
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, abort, current_app, jsonify, redirect, request

from vpsmith.platform.containers import ContainerStore

from .common import csrf_token, operation_registry
from .i18n import translated

# The name `vpsmith.localhost` is loopback (browsers, systemd-resolved), and the links of the launcher use it.
# Thus the access cookie, which is only for that host name, never goes to a different service on 127.0.0.1, on any port.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "vpsmith.localhost"})
ACCESS_COOKIE = "vpsmith_access"
START_TICKET_SECONDS = 120
START_TICKET_MIN_BYTES = 16  # a shorter ticket, also an empty ticket file, never opens Studio
# The TCP sockets of this host (Linux). Each row has the local address, the remote address and the user of a socket.
TCP_SOCKETS = Path("/proc/net/tcp")
# While a target operation is in progress, Studio accepts only these POSTs: they do not change the project.
BUSY_ENDPOINTS = frozenset({"target.cancel_operation", "setup.choose_language"})
# The GETs that never read the open project: the static files, the live output of an operation and `ansible-doc`.
UNLOCKED_ENDPOINTS = frozenset({"static", "target.operation_events", "packages.ansible_documentation"})


def studio_hosts() -> frozenset[str]:
    """The Host names of Studio: loopback and the names in `VPSMITH_ALLOWED_HOSTS`, without the brackets of IPv6."""
    names = os.environ.get("VPSMITH_ALLOWED_HOSTS", "").split(",")
    hosts = LOOPBACK_HOSTS | {name.strip().lower() for name in names if name.strip()}
    return frozenset(host.strip("[]") for host in hosts)


@dataclass(frozen=True)
class RequestGuard:
    """The guard at the start of each request (`before_request`). It refuses a request with 403."""

    hosts: frozenset[str]  # the Host names from `studio_hosts`
    ticket_file: Path | None  # the start ticket of the launcher, beside its access file

    def __call__(self) -> Response | None:
        # A Host that is not a Studio address comes from a different origin, for example from a DNS rebind attack.
        if urlsplit(f"//{request.host}").hostname not in self.hosts:
            return _refused("Request Host is not an allowed Studio address.")
        offered = request.args.get("access")
        # Bytes: with text that is not ASCII, `compare_digest` raises an exception.
        # The error page then shows the shell to a caller without access.
        if offered is not None:
            return self._open_studio(offered.encode())
        if not hmac.compare_digest(request.cookies.get(ACCESS_COOKIE, "").encode(), _access_key()):
            return _refused("Open VPSmith Studio through the access link printed at startup.")
        if request.method == "POST":
            _require_same_origin()
        return None

    def _open_studio(self, offered: bytes) -> Response:
        """Set the access cookie for the access key or for a fresh start ticket. Then go to the path of the link."""
        key = _access_key()
        if not (hmac.compare_digest(offered, key) or self._redeem(offered)):
            return _refused("Invalid or already used VPSmith Studio access link.")
        response = redirect(request.path)
        response.set_cookie(ACCESS_COOKIE, key.decode(), httponly=True, samesite="Strict", path="/")
        return response

    def _redeem(self, offered: bytes) -> bool:
        """True if `offered` is the fresh start ticket. Studio then removes it: a ticket opens Studio one time only.

        Each local user can read the ticket in the command line of the browser. Thus a ticket from a different
        user opens nothing and stays for the browser of the user that started Studio.
        """
        if self.ticket_file is None or _from_other_user(request.environ):
            return False
        try:
            stored = self.ticket_file.read_bytes().strip()
            fresh = time.time() - self.ticket_file.stat().st_mtime < START_TICKET_SECONDS
            matched = fresh and len(stored) >= START_TICKET_MIN_BYTES and hmac.compare_digest(stored, offered)
            if not matched:
                return False
            self.ticket_file.unlink()
        except OSError:
            return False
        return True


def _from_other_user(environ: dict) -> bool:
    """True if the kernel names a different local user, not root, as the owner of the client socket of the request.

    Without the socket in `TCP_SOCKETS` (no Linux, or a client that is not on this host), Studio cannot tell: False.
    """
    try:
        address = struct.unpack("=I", socket.inet_aton(environ["REMOTE_ADDR"]))[0]
        client = f"{address:08X}:{int(environ['REMOTE_PORT']):04X}"
        server_port = f":{int(environ['SERVER_PORT']):04X}"
        rows = [row.split() for row in TCP_SOCKETS.read_text(encoding="ascii").splitlines()[1:]]
    except (KeyError, ValueError, OSError):
        return False
    owners = {row[7] for row in rows if len(row) > 7 and row[1] == client and row[2].endswith(server_port)}
    return bool(owners - {"0", str(os.getuid())})


def _access_key() -> bytes:
    return current_app.config["VPSMITH_ACCESS_KEY"].encode()


def _refused(text: str) -> Response:
    """A plain text answer with 403. The HTML shell shows the open project, thus a refused request never gets it."""
    return Response(f"{translated(text)}\n", 403, mimetype="text/plain")


def _require_same_origin() -> None:
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        abort(403, "POST requests require a same-origin Origin or Referer")
    parsed = urlsplit(source)
    if parsed.scheme not in {"http", "https"} or parsed.netloc != request.host:
        abort(403, "external Origin is not allowed")


def deny_framing(response: Response) -> Response:
    """No frames: in a frame of a different page, a click of the user can send a Studio form with its CSRF token."""
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


def lock_views(app: Flask, containers: ContainerStore) -> None:
    """Put each view under the project lock, except the GETs in `UNLOCKED_ENDPOINTS`. Thus the seal sees no write."""
    for rule in app.url_map.iter_rules():
        if "POST" in rule.methods:
            app.view_functions[rule.endpoint] = _serialized(app.view_functions[rule.endpoint], containers)
        elif rule.endpoint not in UNLOCKED_ENDPOINTS:
            app.view_functions[rule.endpoint] = _reading(app.view_functions[rule.endpoint], containers)


def _serialized(view, containers: ContainerStore):
    """A POST under the project lock, only with the CSRF token of the open project."""

    def locked(*args, **kwargs):
        with containers.request_lock():
            _refuse_while_busy()
            # Compare the token under the project lock: the open project can change while a request waits for the lock.
            if not hmac.compare_digest(request.form.get("_csrf", "").encode(), csrf_token(containers.current).encode()):
                return _stale_form()
            opened = containers.current
            try:
                return view(*args, **kwargs)
            finally:
                if containers.current != opened:
                    current_app.config["VPSMITH_HELD_SECRETS"].clear()  # the entered secrets are for one project only
                    operation_registry().clear()

    return locked


def _refuse_while_busy() -> None:
    if current_app.config.get("VPSMITH_STOPPING"):
        abort(503, "Studio is shutting down")
    # Only the target lock of the registry tells if Studio is busy.
    if operation_registry().running() and request.endpoint not in BUSY_ENDPOINTS:
        abort(409, "An operation is already running. Wait for its result.")


def _stale_form():
    text = "Invalid or outdated form. Reload the page."
    if request.form.get("format") == "json":
        return jsonify(error=translated(text)), 400
    abort(400, text)


def _reading(view, containers: ContainerStore):
    """A GET under the project lock. A page can start Git and write release observations into the workspace."""

    def read(*args, **kwargs):
        with containers.request_lock():
            return view(*args, **kwargs)

    return read
