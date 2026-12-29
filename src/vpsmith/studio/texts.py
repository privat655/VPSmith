"""The UI texts that depend on a value: an operation, its result, a step, a notice or the next action."""

from flask import request

from .i18n import _, when

SETUP_ACTIONS = frozenset(
    {"connect_source", "adopt_core_release", "configure_target", "bootstrap", "apply_core", "adopt_core"}
)
# The operations in the history.
OPERATIONS = {
    "apply": "Installieren",
    "remove": "Entfernen",
    "validate": "Prüfen",
    "validate-all": "Alle prüfen",
    "logs": "Dienstprotokoll",
    "start": "Starten",
    "stop": "Stoppen",
    "restart": "Neu starten",
    "bootstrap": "Verbindung prüfen",
    "test-connection": "Verbindung testen",
    "move-connection": "Verbindung wechseln",
    "snapshot": "Sichern",
    "snapshot-all": "Alle sichern",
    "restore": "Zurückspielen",
    "backup": "App-Export",
    "export-secrets": "Secrets zurückholen",
    "release": "Version anlegen",
    "retarget": "Neuer Server",
    "discard-target": "Server verwerfen",
    "host-key-reset": "Host-Key zurücksetzen",
    "password-change": "Projekt-Passwort ändern",
    "ssh-key-rotate": "SSH-Schlüssel erneuern",
    "git-rebase": "Auf GitHub-Stand setzen",
    "git-adopt": "GitHub-Stand übernehmen",
}
# The navigation area of the live view and of the result page. The other operations belong to "packages".
AREAS = {
    "validate-all": "overview",
    "bootstrap": "setup",
    "test-connection": "project",
    "move-connection": "project",
    "ssh-key-rotate": "project",
    "snapshot": "backups",
    "snapshot-all": "backups",
    "restore": "backups",
    "backup": "backups",
}
STATUSES = {
    "success": "erfolgreich",
    "partial": "teilweise",
    "failed": "fehlgeschlagen",
    "unsupported": "nicht unterstützt",
}
# The states of an operation, as positions in its `TITLES`. A partial success did its work, but the check failed.
RUNNING, SUCCEEDED, FAILED, PARTIAL = range(4)
TITLES = {
    "apply": (
        "{package} {version} wird installiert",
        "{package} {version} läuft",
        "{package} {version} wurde nicht installiert",
        "{package} {version} ist installiert, besteht aber die Prüfung nicht",
    ),
    "remove": (
        "{package} wird entfernt",
        "{package} ist entfernt",
        "{package} wurde nicht entfernt",
    ),
    "validate": (
        "{package} wird geprüft",
        "{package} besteht die Prüfung",
        "{package} besteht die Prüfung nicht",
    ),
    "validate-all": (
        "Alle Packages werden geprüft",
        "Alle Prüfungen bestanden",
        "Nicht alle Prüfungen bestanden",
    ),
    "logs": (
        "Dienstprotokoll von {package} wird geladen",
        "Dienstprotokoll von {package}",
        "Dienstprotokoll von {package} nicht lesbar",
    ),
    "start": (
        "{package} wird gestartet",
        "{package} ist gestartet",
        "{package} ließ sich nicht starten",
    ),
    "stop": (
        "{package} wird gestoppt",
        "{package} ist gestoppt",
        "{package} ließ sich nicht stoppen",
    ),
    "restart": (
        "{package} wird neu gestartet",
        "{package} ist neu gestartet",
        "{package} ließ sich nicht neu starten",
    ),
    "bootstrap": (
        "Verbindung wird geprüft",
        "Der Server ist verbunden",
        "Der Server ist noch nicht bereit",
    ),
    "test-connection": (
        "Verbindung wird getestet",
        "Die Verbindung steht",
        "Keine Verbindung zum Server",
    ),
    "move-connection": (
        "Verbindung wird gewechselt",
        "Die Verbindung ist gewechselt",
        "Die Verbindung wurde nicht gewechselt",
    ),
    "snapshot": (
        "{package} wird gesichert",
        "{package} ist gesichert",
        "{package} wurde nicht gesichert",
        "{package} ist gesichert, läuft danach aber nicht richtig",
    ),
    "snapshot-all": (
        "Alle Packages werden gesichert",
        "Alle Packages sind gesichert",
        "Nicht alle Packages sind gesichert",
        "Alles ist gesichert, aber nicht jedes Package läuft danach richtig",
    ),
    "restore": (
        "Sicherung von {package} wird zurückgespielt",
        "{package} läuft mit den Daten der Sicherung",
        "Die Sicherung wurde nicht zurückgespielt",
        "Die Daten von {package} sind zurück, die Prüfung danach schlug aber fehl",
    ),
    "backup": (
        "App-Export von {package} wird erstellt",
        "Der App-Export von {package} ist fertig",
        "Kein App-Export von {package}",
    ),
    "export-secrets": (
        "Secrets von {package} werden zurückgeholt",
        "Secrets von {package} sind zurückgeholt",
        "Secrets von {package} nicht zurückgeholt",
    ),
    "ssh-key-rotate": (
        "SSH-Schlüssel wird erneuert",
        "Der neue SSH-Schlüssel ist aktiv",
        "Der SSH-Schlüssel wurde nicht erneuert",
        "Der neue SSH-Schlüssel ist aktiv, der alte aber noch eingetragen",
    ),
}
OTHER_TITLES = ("", "Fertig", "Fehlgeschlagen", "Nur teilweise erledigt")
# The steps of a run (`tools.step`).
STEPS = {
    "release": "Version {version} anlegen",
    "backup": "Daten sichern",
    "install": "{version} installieren",
    "check": "Prüfen, ob alles läuft",
    "remove": "App und Daten entfernen",
    "restore": "Daten zurückspielen",
}
STEP_HINTS = {"release": "bleibt dauerhaft in Git", "backup": "steht dabei kurz still"}
# The success messages that a redirect announces with ``?done=<key>``.
NOTICES = {
    "adopted": "Beispiel übernommen.",
    "core-ready": "Core übernommen.",
    "created": "Package angelegt. Fülle jetzt module.yaml und die Playbooks.",
    "file-created": "Datei angelegt.",
    "file-deleted": "Datei gelöscht.",
    "saved": "Gespeichert, Commit {commit}.",
    "pushed": "Alle Commits sind auf GitHub.",
    "released": "Version {version} ist angelegt.",
    "unchanged": "Seit der letzten Version gibt es keine Änderung.",
    "synced": "GitHub-Stand geholt.",
    "rebased": "Deine Commits liegen jetzt auf dem GitHub-Stand.",
    "github-adopted": "GitHub-Stand übernommen, deine lokalen Commits sind verworfen.",
    "pat-saved": "Neuer Token gespeichert.",
    "password-changed": "Passwort geändert. Exportiere eine neue Projektdatei: Ältere öffnen weiter mit dem alten Passwort.",
    "host-key-reset": "Host-Key vergessen. Vergleiche beim nächsten Kontakt den neuen Fingerabdruck.",
    "connection": "Verbindung gespeichert.",
    "retarget": "Neuer Server gespeichert.",
    "target-discarded": "Server verworfen.",
    "snapshot-deleted": "Sicherung gelöscht.",
    "snapshot-undeleted": "Die Sicherung ist wieder da.",
    "storage-connected": "Speicher verbunden. Wähle jetzt, was dort liegen soll.",
    "storage-saved": "Speicherorte gespeichert.",
    "storage-removed": "Speicher getrennt.",
    "export-deleted": "App-Export gelöscht.",
    "migrated": "Das Projekt nutzt jetzt ein neueres Datenformat. Ältere VPSmith-Versionen öffnen es nicht mehr.",
}


def nav_areas() -> tuple:
    return (
        ("overview", _("Übersicht"), "/target"),
        ("packages", "Packages", "/packages"),
        ("backups", _("Sicherungen"), "/project-backups"),
        ("activity", _("Verlauf"), "/history"),
    )


def op_label(name: str) -> str:
    return _(OPERATIONS.get(name, name))


def status_label(name: str) -> str:
    return _(STATUSES.get(name, name))


def operation_title(operation: str | None, names: dict, state: int = RUNNING) -> str:
    """The title of the live view and of the result page. `names` has the `package` and its `version`."""
    titles = TITLES.get(operation, ())
    return _((titles if state < len(titles) else OTHER_TITLES)[state], **names)


def live_title(operation) -> str:
    """The title of a running operation, in the language of the reader."""
    return operation_title(operation.kind, {"package": operation.shown.package, "version": operation.shown.version})


def step_label(name: str, version: str = "") -> str:
    return _(STEPS.get(name, name), version=version)


def step_hint(name: str) -> str:
    return _(STEP_HINTS.get(name, ""))


def notice() -> str | None:
    text = NOTICES.get(request.args.get("done", ""))
    return text and _(text, **{key: request.args.get(key, "")[:80] for key in ("commit", "version")})


def next_action_view(action, package: str) -> dict | None:
    """The next action as a notice with one button, or None if the row of its package shows the action."""
    if action.kind in SETUP_ACTIONS:
        return _link(_("Die Einrichtung ist noch nicht fertig."), _("Einrichtung fortsetzen"), "/setup")
    links = {
        "git_unreachable": (_("GitHub ist nicht erreichbar."), _("Zugang prüfen"), "/settings"),
        "git_diverged": (_("Deine Commits und GitHub weichen voneinander ab."), _("Klären"), "/packages"),
        "git_behind": (_("Auf GitHub liegen neue Änderungen."), _("Ansehen"), "/packages"),
        "git_ahead": (_("Lokale Commits sind noch nicht auf GitHub."), _("Ansehen"), "/packages"),
        "git_dirty": (_("Im Projekt liegen Dateien ohne Commit."), _("Ansehen"), "/packages"),
    }
    if action.kind in links:
        return _link(*links[action.kind])
    if action.kind in {"rebuild_apply", "rebuild_first_app"}:
        restore = _("Seine Daten spielst du danach zurück.")
        dns = _("Stelle vorher DNS auf die neue Adresse um. Die Daten spielst du danach zurück.")
        return {
            "title": _("Neuer Server: {package} wieder installieren", package=package),
            "detail": dns if action.kind == "rebuild_first_app" else restore,
            "button": _("Wieder installieren"),
            "form": f"/target/{action.package_id}/plan/apply",
            "fields": {"version": action.version},
        }
    if action.kind == "rebuild_restore":
        return {
            "title": _("Neuer Server: Daten von {package} zurückspielen", package=package),
            "detail": _("Sicherung von {time}", time=when(action.created_at)),
            "button": _("Sicherung ansehen"),
            "form": "/internal-snapshots/restore/plan",
            "fields": {"snapshot": action.snapshot},
        }
    if action.kind == "stale_validation":
        return {
            "title": _("Eine Prüfung ist fällig."),
            "button": _("Alle prüfen"),
            "form": "/target/validate-all",
        }
    return None


def _link(title: str, button: str, href: str) -> dict:
    return {"title": title, "button": button, "href": href}
