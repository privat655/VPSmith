"""The rail: the way of a package from its draft over its version to the server.

Each stop has a label, a value and a tone: "ok", "hot" (waits or runs), "open" (not there) or "bad" (failed).
"""

from vpsmith.platform.model import PackageRef
from vpsmith.platform.workspace import PackageStatus

from .i18n import _, plural


def rail(draft: tuple, version: tuple, server: tuple) -> tuple:
    return (_("Entwurf"), *draft), (_("Version"), *version), (_("Server"), *server)


def draft_stop(newest: str | None, changed: int) -> tuple:
    """The stop of a draft with `changed` files that differ from the `newest` version."""
    if newest is None:
        return _("neu"), "hot"
    if changed:
        return plural(changed, "1 Datei geändert", "{count} Dateien geändert"), "hot"
    return newest, "ok"


def server_stop(ref: PackageRef | None) -> tuple:
    return (ref.version, "ok") if ref else (_("nicht installiert"), "open")


def package_rail(ref: PackageRef | None, status: PackageStatus | None) -> tuple:
    """The rail of a package. Without a `status`, Studio can read neither its draft nor its release."""
    newest = status.releases[-1][0] if status and status.releases else (ref.version if ref else None)
    return rail(_draft(status, newest), _version(ref, newest), _server(ref, status))


def _draft(status: PackageStatus | None, newest: str | None) -> tuple:
    if status is None or status.changed is None:
        return _("nicht lesbar"), "bad"
    return draft_stop(newest, len(status.changed))


def _version(ref: PackageRef | None, newest: str | None) -> tuple:
    if newest is None:
        return _("noch keine"), "open"
    return newest, "ok" if ref is not None and ref.version == newest else "hot"


def _server(ref: PackageRef | None, status: PackageStatus | None) -> tuple:
    value, tone = server_stop(None if status and status.rebuilding else ref)
    return value, "bad" if status and package_problem(status) else tone


def package_problem(status: PackageStatus) -> dict | None:
    """The history entry of the last install or check of the package, if it failed."""
    if status.failed_install:
        return status.failed_install
    failed = status.validation is not None and status.validation.get("status") == "failed"
    return status.validation if failed else None
