"""Signed plans, and the secrets that Studio keeps in memory for a plan until its confirmation."""

import base64
import hashlib
import hmac
import json
import secrets
import time

from flask import abort, current_app

from vpsmith.platform.containers import OpenContainer
from vpsmith.platform.manifest import ModulePackage

from .common import containers, workspace

PLAN_LIFETIME = 900


def plan_context(*packages: ModulePackage | None, held: dict | None = None) -> str:
    """A signature of the `state` and the secrets of `packages` and `held`. A plan keeps it, not the values."""
    context = {
        "state": workspace().state.to_dict(),
        "secrets": workspace().stored_secrets(*(package for package in packages if package)),
        "held": held or {},
    }
    return _sign(json.dumps(context, sort_keys=True, separators=(",", ":")))


def hold_secrets(values: dict) -> str | None:
    """Keep the secrets of a plan in memory until its confirmation. Give the random id that the plan uses for them."""
    if not values:
        return None
    held, now = current_app.config["VPSMITH_HELD_SECRETS"], int(time.time())
    for key, (_session, issued, _values) in tuple(held.items()):
        if now - issued > PLAN_LIFETIME:
            held.pop(key, None)
    key = secrets.token_urlsafe(24)
    held[key] = (containers().current.session_id, now, dict(values))
    return key


def take_held_secrets(key: str | None) -> dict:
    """Remove the secrets that `hold_secrets` keeps for `key` and give them.

    Expired secrets or secrets of a different session stop the request with 409.
    """
    if key is None:
        return {}
    session, issued, values = current_app.config["VPSMITH_HELD_SECRETS"].pop(key, (None, 0, {}))
    if not (_in_session(session, containers().current) and _fresh(issued, int(time.time()))):
        abort(409, "Die eingegebenen Secrets sind abgelaufen. Erstelle den Plan neu.")
    return values


def sign_plan(payload: dict) -> str:
    current = containers().current
    if current is None:
        abort(409, "no project is open")
    envelope = {
        "issued_at": int(time.time()),
        "nonce": secrets.token_urlsafe(24),
        "project": current.name,
        "session": current.session_id,
        "payload": payload,
    }
    raw = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{encoded}.{_sign(encoded)}"


def read_plan(token: str, operations: set[str] | frozenset[str], *, consume: bool = True) -> dict:
    """The payload of a signed plan for one of `operations`.

    With `consume`, the nonce becomes used. Without it, a confirmation that the page rejects keeps the nonce.
    """
    envelope = _signed_envelope(token)
    current, now = containers().current, int(time.time())
    if not _current_plan(envelope, current, now):
        abort(400, "Der Plan ist abgelaufen (15 Minuten) oder gehört zu einer anderen Sitzung. Erstelle ihn neu.")
    payload = envelope["payload"]
    if payload.get("operation") not in operations:
        abort(400, "invalid or missing plan token")
    used = current_app.config["VPSMITH_USED_PLAN_NONCES"]
    _remove_expired(used, now)
    if envelope["nonce"] in used:
        abort(409, "Dieser Plan wurde bereits ausgeführt. Erstelle einen neuen Plan.")
    if consume:
        used[envelope["nonce"]] = now
    return payload


def _signed_envelope(token: str) -> object:
    """The JSON value of a token with a correct signature. Abort with 400 for all other tokens."""
    try:
        encoded, signature = token.split(".", 1)
        if not hmac.compare_digest(signature, _sign(encoded)):
            raise ValueError
        return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, TypeError, json.JSONDecodeError):
        abort(400, "invalid or missing plan token")


def _current_plan(envelope: object, current: OpenContainer | None, now: int) -> bool:
    """`True` if `envelope` has all values of a plan, is for the session of the open project and is not expired."""
    return (
        _complete(envelope)
        and _in_session(envelope.get("session"), current)
        and envelope.get("project") == current.name
        and _fresh(envelope["issued_at"], now)
    )


def _complete(envelope: object) -> bool:
    return (
        isinstance(envelope, dict)
        and type(envelope.get("issued_at")) is int
        and isinstance(envelope.get("nonce"), str)
        and isinstance(envelope.get("payload"), dict)
    )


def _in_session(session: object, current: OpenContainer | None) -> bool:
    return current is not None and session == current.session_id


def _fresh(issued: int, now: int) -> bool:
    return 0 <= now - issued <= PLAN_LIFETIME


def _remove_expired(used: dict[str, int], now: int) -> None:
    """Remove the nonces that are in `used` for more than `PLAN_LIFETIME` seconds. Their plans are expired."""
    for nonce, used_at in tuple(used.items()):
        if now - used_at > PLAN_LIFETIME:
            used.pop(nonce, None)


def _sign(text: str) -> str:
    return hmac.new(_plan_signing_key(), text.encode(), hashlib.sha256).hexdigest()


def _plan_signing_key() -> bytes:
    key = current_app.config["VPSMITH_PLAN_SIGNING_KEY"]
    return key.encode() if isinstance(key, str) else bytes(key)
