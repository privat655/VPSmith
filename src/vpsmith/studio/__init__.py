import atexit
import os
import secrets
import signal
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import yaml
from flask import Flask, render_template
from werkzeug.exceptions import (
    HTTPException,
    InternalServerError,
    MethodNotAllowed,
    NotFound,
    RequestEntityTooLarge,
)

from vpsmith.platform.ansible import AnsibleError
from vpsmith.platform.backup import BackupError
from vpsmith.platform.containers import ContainerError, ContainerStore
from vpsmith.platform.external import ExternalError
from vpsmith.platform.gitsync import GitSyncError
from vpsmith.platform.lifecycle import LifecycleError
from vpsmith.platform.manifest import PackageError
from vpsmith.platform.operations import OperationRegistry
from vpsmith.platform.project_copies import copy_project_file
from vpsmith.platform.runner import RunnerError
from vpsmith.platform.secrets import SecretsError
from vpsmith.platform.workspace import WorkspaceError

from .common import FormError, form_page, form_rejected
from .guards import RequestGuard, deny_framing, lock_views, studio_hosts
from .i18n import _, local_time, plural, size, translated, when
from .shell import shell_context
from .texts import live_title, op_label, status_label, step_hint, step_label

PLATFORM_ERRORS = (
    (SecretsError, 400, "secret operation failed"),
    (BackupError, 400, None),
    (ExternalError, 400, None),
    (RunnerError, 400, None),
    (LifecycleError, 409, None),
    (AnsibleError, 400, None),
    (GitSyncError, 400, None),
    (ContainerError, 400, None),
    (PackageError, 400, None),
    (WorkspaceError, 409, None),
)

FORM_FIELD_LIMIT = 4 * 1024 * 1024  # the largest package file the editor saves in one form field


def _platform_error(message, code):
    def handler(error):
        return render_template("error.html", message=message or str(error), code=code), code

    return handler


def versions(root: Path) -> str:
    """Studio, its controller and the pinned collection, as the footer and `vpsmith status` show them."""

    def installed(name):
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return "missing"

    try:
        pins = yaml.safe_load((root / "requirements.yml").read_text(encoding="utf-8"))["collections"]
        general = next(item["version"] for item in pins if item["name"] == "community.general")
    except (OSError, yaml.YAMLError, KeyError, TypeError, StopIteration):
        general = "unknown"
    return f"VPSmith {installed('vpsmith')} · ansible-core {installed('ansible-core')} · community.general {general}"


def create_app(data_dir: Path | None = None, config: Mapping | None = None) -> Flask:
    resolved_data_dir = Path(data_dir or os.environ.get("VPSMITH_DATA_DIR", "/data"))
    root = Path(__file__).resolve().parents[3]  # the source layout, also in a station install
    containers = ContainerStore(resolved_data_dir)
    app = Flask(__name__)
    app.config.update(
        VPSMITH_DATA_DIR=resolved_data_dir,
        # Loopback is shared by every local OS user: requests must prove they hold this key.
        VPSMITH_ACCESS_KEY=secrets.token_urlsafe(32),
        VPSMITH_CSRF_TOKEN=secrets.token_urlsafe(32),
        VPSMITH_PLAN_SIGNING_KEY=secrets.token_bytes(32),
        VPSMITH_EXAMPLES_DIR=root / "packages-examples",
        VPSMITH_VERSIONS=versions(root),
        VPSMITH_CONTAINERS=containers,
        VPSMITH_OPERATION_REGISTRY=OperationRegistry(),
        VPSMITH_USED_PLAN_NONCES={},
        # Secrets entered for a plan, by plan id, until its confirmation stores them (never on disk before).
        VPSMITH_HELD_SECRETS={},
        MAX_FORM_MEMORY_SIZE=FORM_FIELD_LIMIT,
    )
    if config:
        app.config.update(config)

    access_file = os.environ.get("VPSMITH_ACCESS_FILE")
    # Every local user can read command lines, so the launcher opens the browser with a single-use
    # start ticket it writes beside the access file; the access key itself never reaches a command line.
    # Studio accepts the ticket only from its own user (`guards._from_other_user`).
    ticket_file = Path(access_file).with_name("ticket") if access_file else None
    containers.after_seal = lambda project, sealed: copy_project_file(project.path, sealed, project.backups)
    process = _StudioProcess(app, containers, access_file, ticket_file)
    app.extensions["vpsmith_shutdown"] = process.shutdown
    app.extensions["vpsmith_announce"] = process.announce
    if not app.testing:
        process.install()
    _register_pages(app)
    app.context_processor(lambda: shell_context(containers))
    app.before_request(RequestGuard(studio_hosts(), ticket_file))
    app.after_request(deny_framing)

    @app.get("/")
    def home():
        return render_template(
            "home.html",
            projects=containers.list_projects(),
            unsealed=containers.unsealed,
        )

    # Start-page forms render the start page again when rejected.
    form_page(
        "setup.create_project",
        "setup.open_project",
        "setup.recover_project",
        "setup.discard_unsealed",
        "backup.import_project_backup",
        "found.find_projects",
    )(home)
    lock_views(app, containers)
    return app


def _register_pages(app: Flask) -> None:
    from .routes_backup import bp as backup_bp
    from .routes_found import bp as found_bp
    from .routes_packages import bp as packages_bp
    from .routes_setup import bp as setup_bp
    from .routes_storage import PROVIDERS
    from .routes_storage import bp as storage_bp
    from .routes_target import bp as target_bp

    app.register_blueprint(setup_bp)
    app.register_blueprint(target_bp)
    app.register_blueprint(packages_bp)
    app.register_blueprint(backup_bp)
    app.register_blueprint(storage_bp)
    app.register_blueprint(found_bp)
    app.jinja_env.globals.update(
        _=_,
        plural=plural,
        step_label=step_label,
        step_hint=step_hint,
        live_title=live_title,
        storage_providers=PROVIDERS,
    )
    app.jinja_env.filters.update(
        op_label=op_label,
        status_label=status_label,
        translated=translated,
        local_time=local_time,
        when=when,
        size=size,
        place_name=lambda place, places: places.get(place, place),
    )
    app.register_error_handler(FormError, form_rejected)
    for exception, code, message in PLATFORM_ERRORS:
        app.register_error_handler(exception, _platform_error(message, code))
    app.register_error_handler(HTTPException, _http_error)


def _http_error(error: HTTPException):
    """The error page of an HTTP error. An unknown page, a request that is too large and a crash get their own text."""
    message = error.description
    if message in {NotFound.description, MethodNotAllowed.description}:
        message = "This page does not exist."
    elif message == InternalServerError.description:
        message = "Studio had an internal error. The Studio log has the details."
    elif error.code == RequestEntityTooLarge.code:
        message = f"The request is too large: at most {FORM_FIELD_LIMIT // (1024 * 1024)} MiB per form field."
    return render_template("error.html", message=message, code=error.code), error.code


@dataclass(frozen=True)
class _StudioProcess:
    """The steps at the start and at the stop of Studio. The launchers use `announce` and `shutdown`."""

    app: Flask
    containers: ContainerStore
    access_file: str | None  # the file of the access link, if the launcher gives one
    ticket_file: Path | None  # the start ticket beside the access file

    def install(self) -> None:
        """Show the access link for the Flask CLI. Seal the project at the exit and at a stop signal."""
        if not os.environ.get("VPSMITH_LAUNCHER"):  # the Flask CLI binds the port after `create_app` returns
            self.announce()
        atexit.register(self.shutdown)
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self._stop)
            signal.signal(signal.SIGINT, self._stop)

    def announce(self) -> None:
        """Write or show the access link. The launchers do this when the port is open, thus the link means "ready"."""
        # Only the OS user that starts Studio can read the access file. Each port of the launcher accepts the same key.
        link = f"/?access={self.app.config['VPSMITH_ACCESS_KEY']}"
        if not self.access_file:
            print(f"VPSmith Studio access link: {link}", flush=True)
            return
        descriptor = os.open(self.access_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(link + "\n")
        print(f"VPSmith Studio access link written to {self.access_file}", flush=True)

    def shutdown(self) -> bool:
        """Wait for the target operation, then seal. False keeps the workspace for a recovery at the next start."""
        config = self.app.config
        if "VPSMITH_SEALED" in config:  # the launcher and `atexit` can each call this function
            return config["VPSMITH_SEALED"]
        config["VPSMITH_STOPPING"] = True
        self._await_operation()
        if self.access_file:
            Path(self.access_file).unlink(missing_ok=True)
            self.ticket_file.unlink(missing_ok=True)
        config["VPSMITH_SEALED"] = sealed = self._seal()
        if self.containers.current is None:
            config["VPSMITH_OPERATION_REGISTRY"].clear()
        return sealed

    def _await_operation(self) -> None:
        """Wait until the target operation stops. A further stop signal cancels the operation (`_stop`)."""
        with self.containers.request_lock():
            operation = self.app.config["VPSMITH_OPERATION_REGISTRY"].current()
        # The operation seals the project under the project lock. Thus the stop waits for it without the lock.
        if operation is None:
            return
        self.app.extensions["vpsmith_awaited"] = operation
        with operation.condition:
            operation.condition.wait_for(lambda: operation.status not in {"pending", "running"})

    def _seal(self) -> bool:
        try:
            self.containers.close()
        except Exception:
            self.app.logger.error(
                "Project shutdown failed; an unsealed workspace stays in %s and Studio offers to reseal it at "
                "next start, which also removes the scratch of an interrupted delete.",
                self.containers.open_root,
                exc_info=True,
            )
            return False
        return not self.containers.unsealed and self.containers.current is None

    def _stop(self, _signum, _frame) -> None:
        if not self.app.config.get("VPSMITH_STOPPING"):
            self.app.config["VPSMITH_STOPPING"] = True
            raise SystemExit(0)
        # Studio stops already. A further signal cancels the operation that the stop waits for, never the seal.
        # It takes no lock, because the main thread that the signal interrupts can hold that lock.
        awaited = self.app.extensions.get("vpsmith_awaited")
        if awaited is not None:
            awaited.cancellation.cancel()
