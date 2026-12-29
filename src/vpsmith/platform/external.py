"""The external storages of a project, as the management station reaches them.

A bucket has one folder for each project:

- ``<project>/backups`` is a restic repository. The target writes the backups into it (``external_backups``), and the
  station lists, deletes and downloads them. restic encrypts everything with a random password of the project.
- ``<project>/project`` has the newest copies of the project file. age encrypts it with the project password.

restic and rclone get the access in their environment, never on the command line.
"""

import json
import os
import re
import secrets
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .secrets import delete_secret_values, load_optional_secrets, merge_secret_values
from .storage_settings import ExternalStorage, StorageSettings
from .tools import ProcessOptions, run

BACKUP_PASSWORD_SECRET = "__vpsmith_backup_password"
PROJECT_COPIES = 10  # the newest copies of the project file in each external storage
COPY_PATH = re.compile(r"([^/]+)/project/\d{8}T\d{6}Z-[0-9a-f]{8}\.vpsmith\.age")
AWS_REGION = re.compile(r"s3[.-]([a-z0-9-]+)\.amazonaws\.com")
SHORT, LONG = 90, 1800  # the time limits in seconds: a question to the storage, and a transfer or a cleanup
NO_REPOSITORY = 10  # the exit code of restic if there is no repository
WRONG_PASSWORD = 12
# What the tools say if the bucket is missing, the access is refused or the storage is not reachable.
NO_BUCKET = re.compile(r"NoSuchBucket|bucket (does not exist|not found)", re.I)
REFUSED = re.compile(
    r"InvalidAccessKeyId|SignatureDoesNotMatch|Access ?Denied|Forbidden|Unauthorized|status code: 40[13]|not entitled"
    r"|Malformed Access Key",
    re.I,
)
OFFLINE = re.compile(
    r"no such host|connection refused|network is unreachable|i/o timeout|deadline exceeded|no route to host"
    r"|TLS handshake|x509",
    re.I,
)


class ExternalError(RuntimeError):
    """An external storage did not do what Studio asked for."""


@dataclass(frozen=True, slots=True)
class StorageAccess:
    """An external storage with its access key and the password of the backups of the project."""

    storage: ExternalStorage
    project: str
    key_id: str
    key: str
    password: str = ""

    @property
    def repository(self) -> str:
        return f"s3:https://{self.storage.endpoint}/{self.storage.bucket}/{self.project}/backups"

    def error(self, output: str) -> ExternalError:
        """The error for the user from the output of a tool."""
        name = self.storage.name
        if NO_BUCKET.search(output):
            return ExternalError(f"The bucket {self.storage.bucket} does not exist at {name}.")
        if REFUSED.search(output):  # Backblaze also refuses when a daily limit (Caps & Alerts) is used up
            return ExternalError(
                f"{name} refused the access. Check the key, its rights for the bucket and the daily limits of the "
                "account."
            )
        if OFFLINE.search(output):
            return ExternalError(f"{name} is not reachable. Check the endpoint and the internet connection.")
        lines = [line for line in output.replace(self.key, "[REDACTED]").splitlines() if line.strip()]
        return ExternalError(f"{name} reports an error: {lines[-1][-300:] if lines else 'no details'}")


def _key_ids(storage_id: str) -> tuple[str, str]:
    return f"__vpsmith_storage_{storage_id}_key_id", f"__vpsmith_storage_{storage_id}_key"


def save_storage_key(data_dir: Path, storage_id: str, key_id: str, key: str) -> None:
    merge_secret_values(data_dir, None, dict(zip(_key_ids(storage_id), (key_id, key), strict=True)))


def delete_storage_key(data_dir: Path, storage_id: str) -> None:
    delete_secret_values(data_dir, None, _key_ids(storage_id))


def backup_password(data_dir: Path) -> str:
    """The password of the external backups of the project. It stays the same: older backups need it."""
    stored = load_optional_secrets(data_dir, None, [BACKUP_PASSWORD_SECRET])
    if not stored:
        stored = {BACKUP_PASSWORD_SECRET: secrets.token_urlsafe(32)}
        merge_secret_values(data_dir, None, stored)
    return stored[BACKUP_PASSWORD_SECRET]


def storage_accesses(data_dir: Path, project: str, settings: StorageSettings) -> dict[str, StorageAccess]:
    """The access to each external storage of the project. Without external storages, this reads no secrets."""
    if not settings.storages:
        return {}
    wanted = [BACKUP_PASSWORD_SECRET, *(name for storage in settings.storages for name in _key_ids(storage.id))]
    stored = load_optional_secrets(data_dir, None, wanted)
    return {
        storage.id: StorageAccess(
            storage,
            project,
            *(stored.get(name, "") for name in _key_ids(storage.id)),
            stored.get(BACKUP_PASSWORD_SECRET, ""),
        )
        for storage in settings.storages
    }


@dataclass(frozen=True, slots=True)
class ExternalStore:
    """The work of the station in one external storage. Tests give a fake `execute`."""

    access: StorageAccess
    execute: Callable = run

    # The restic repository of the backups ----------------------------------------------
    def open_repository(self) -> None:
        """Make the repository if there is none. Refuse one of a different project with the same name."""
        found = self._restic("cat", "config", "--no-lock", ok=(0, NO_REPOSITORY, WRONG_PASSWORD))
        if found.returncode == WRONG_PASSWORD:
            raise ExternalError(
                f"The bucket already has backups of a different project with the name {self.access.project}. "
                "Use a different bucket."
            )
        if found.returncode == NO_REPOSITORY:
            self._restic("init", "--quiet")

    def snapshots(self) -> list[dict]:
        completed = self._restic("snapshots", "--json", "--no-lock")
        try:
            return json.loads(completed.stdout) or []
        except (json.JSONDecodeError, TypeError) as exc:
            raise ExternalError(f"{self.access.storage.name} gave no list of the backups.") from exc

    def forget(self, snapshot_ids: list[str]) -> None:
        """Delete backups. The space of data that shares a file with newer data becomes free at the next backup."""
        # Without a limit of unused data, restic would download data to this machine and pack it again.
        self._restic("forget", "--quiet", "--prune", "--max-unused", "unlimited", *snapshot_ids, timeout=LONG)

    def archive_command(self, snapshot_id: str) -> tuple[list[str], dict[str, str | None]]:
        """The command that writes a backup as a tar archive to its output, and its environment."""
        return ["restic", "dump", "--no-lock", "--archive", "tar", snapshot_id, "/"], self._restic_env()

    # The copies of the project file ----------------------------------------------------
    def check_access(self) -> None:
        """Write, read and delete a small file."""
        name, content = f"{self.access.project}/access-test-{uuid.uuid4().hex}", uuid.uuid4().hex
        self._rclone("rcat", self._remote(name), input_text=content)
        read = self._rclone("cat", self._remote(name)).stdout
        self._rclone("deletefile", self._remote(name))
        if read != content:
            raise ExternalError(f"{self.access.storage.name} did not give the test file back.")

    def add_project_file(self, project_file: Path) -> None:
        """Copy the encrypted project file to the storage, then keep the newest copies (`PROJECT_COPIES`)."""
        name = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.vpsmith.age"
        self._rclone("copyto", str(project_file), self._remote(f"{self.access.project}/project/{name}"))
        for older in self.project_files().get(self.access.project, [])[PROJECT_COPIES:]:
            self._rclone("deletefile", self._remote(older))

    def project_files(self) -> dict[str, list[str]]:
        """The paths of the project files in the bucket for each project, newest first."""
        listed = self._rclone("lsf", "--recursive", "--files-only", "--include", "/*/project/*", self._remote(""))
        found: dict[str, list[str]] = {}
        for path in sorted((listed.stdout or "").splitlines(), key=lambda path: path.rsplit("/", 1)[-1], reverse=True):
            copy = COPY_PATH.fullmatch(path)
            if copy:
                found.setdefault(copy[1], []).append(path)
        return found

    def fetch_project_file(self, path: str, destination: Path) -> None:
        self._rclone("copyto", self._remote(path), str(destination), timeout=LONG)

    # Commands ----------------------------------------------------------------------------
    def _remote(self, path: str) -> str:
        return f"storage:{self.access.storage.bucket}/{path}"

    def _restic_env(self) -> dict[str, str | None]:
        return {
            **{name: None for name in os.environ if name.startswith(("RESTIC_", "AWS_"))},
            "RESTIC_REPOSITORY": self.access.repository,
            "RESTIC_PASSWORD": self.access.password,
            "AWS_ACCESS_KEY_ID": self.access.key_id,
            "AWS_SECRET_ACCESS_KEY": self.access.key,
        }

    def _restic(self, *arguments: str, ok=(0,), timeout: float = SHORT) -> subprocess.CompletedProcess[str]:
        return self._run(["restic", *arguments], ProcessOptions(env=self._restic_env()), ok, timeout)

    def _rclone(self, *arguments: str, input_text=None, timeout: float = SHORT) -> subprocess.CompletedProcess[str]:
        region = AWS_REGION.fullmatch(self.access.storage.endpoint)
        remote = {
            "TYPE": "s3",
            "PROVIDER": "AWS" if region else "Other",
            "REGION": region[1] if region else "",
            "ENDPOINT": f"https://{self.access.storage.endpoint}",
            "ACCESS_KEY_ID": self.access.key_id,
            "SECRET_ACCESS_KEY": self.access.key,
            # A key for one bucket must not look for the bucket or make it.
            "NO_CHECK_BUCKET": "true",
        }
        env = {
            **{name: None for name in os.environ if name.startswith("RCLONE_")},
            **{f"RCLONE_CONFIG_STORAGE_{name}": value for name, value in remote.items()},
            "RCLONE_CONFIG": os.devnull,
        }
        argv = ["rclone", "--contimeout", "15s", "--retries", "2", "--low-level-retries", "4", *arguments]
        return self._run(argv, ProcessOptions(env=env, input_text=input_text), (0,), timeout)

    def _run(self, argv: list[str], options: ProcessOptions, ok: tuple[int, ...], timeout: float):
        try:
            completed = self.execute(argv, options=options, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ExternalError(f"{self.access.storage.name} did not answer in time.") from exc
        except OSError as exc:
            raise ExternalError(f"{argv[0]} is not installed. Start Studio again to install it.") from exc
        if completed.returncode not in ok:
            raise self.access.error(completed.stderr or completed.stdout or "")
        return completed
