"""Where the backups and the project file of a project go. The settings are a part of the project state."""

import re
from dataclasses import dataclass

from .checks import ModelError, exact_fields, nonempty_string, string_tuple, target_host, whole_number

# A bucket name: it becomes a part of a URL and of a path. Backblaze also accepts capital letters.
BUCKET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{1,61}[A-Za-z0-9]$")
LOCAL = "local"  # the place of a backup on this machine; the other places are ids of external storages
STORAGE_IDS = ("s1", "s2")  # at most two external storages, thus two independent copies
MAX_KEEP = 100
MAX_KEEP_DELETED_DAYS = 365


@dataclass(frozen=True, slots=True)
class ExternalStorage:
    """An S3 bucket for encrypted backups. Its access key is a secret of the project (`external.storage_access`)."""

    id: str
    name: str
    endpoint: str  # the host of the S3 API, without a scheme
    bucket: str

    def __post_init__(self):
        if self.id not in STORAGE_IDS:
            raise ModelError(f"unsupported external storage id: {self.id!r}")
        nonempty_string(self.name, "external storage name")
        target_host(self.endpoint)
        if not isinstance(self.bucket, str) or not BUCKET.fullmatch(self.bucket):
            raise ModelError("The bucket name is not valid.")

    @classmethod
    def from_dict(cls, raw: object) -> "ExternalStorage":
        return cls(**exact_fields(raw, {"id", "name", "endpoint", "bucket"}, "external storage"))

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "endpoint": self.endpoint, "bucket": self.bucket}


@dataclass(frozen=True, slots=True)
class BackupPlan:
    """Where the backups of one cause go, and how many of them stay for each package."""

    local: bool = True
    storages: tuple[str, ...] = ()
    keep: int = 5

    def __post_init__(self):
        if not isinstance(self.local, bool):
            raise ModelError("backup plan local must be boolean")
        if not self.local and not self.storages:
            raise ModelError("Choose at least one place for each kind of backup.")
        whole_number(self.keep, "The number of backups to keep", 1, MAX_KEEP)

    @property
    def places(self) -> tuple[str, ...]:
        return (*((LOCAL,) if self.local else ()), *self.storages)

    @classmethod
    def from_dict(cls, raw: object) -> "BackupPlan":
        fields = exact_fields(raw, {"local", "storages", "keep"}, "backup plan")
        return cls(fields["local"], string_tuple(fields["storages"], "backup plan storages"), fields["keep"])

    def to_dict(self) -> dict:
        return {"local": self.local, "storages": list(self.storages), "keep": self.keep}


@dataclass(frozen=True, slots=True)
class StorageSettings:
    """The external storages of a project, and what goes there. The project file always stays on this machine too."""

    storages: tuple[ExternalStorage, ...] = ()
    update: BackupPlan = BackupPlan()
    manual: BackupPlan = BackupPlan()
    project_file: tuple[str, ...] = ()  # the storages that get a copy of the project file
    keep_deleted_days: int = 30  # a backup deleted by hand can come back for this time; 0 deletes at once
    replace_local: bool = False  # a new external backup replaces older ones that only the old settings kept here

    def __post_init__(self):
        known = [storage.id for storage in self.storages]
        if len(set(known)) != len(known):
            raise ModelError("external storage ids must be unique")
        if not {*self.update.storages, *self.manual.storages, *self.project_file} <= set(known):
            raise ModelError("the storage settings name an unknown external storage")
        if not isinstance(self.replace_local, bool):
            raise ModelError("replace_local must be boolean")
        whole_number(self.keep_deleted_days, "The days to keep deleted backups", 0, MAX_KEEP_DELETED_DAYS)

    def plan(self, cause: str) -> BackupPlan:
        return self.update if cause == "update" else self.manual

    def storage(self, storage_id: str) -> ExternalStorage | None:
        return next((storage for storage in self.storages if storage.id == storage_id), None)

    @classmethod
    def from_dict(cls, raw: object) -> "StorageSettings":
        names = {"storages", "update", "manual", "project_file", "keep_deleted_days", "replace_local"}
        fields = exact_fields(raw, names, "storage settings")
        if not isinstance(fields["storages"], list):
            raise ModelError("external storages must be a list")
        return cls(
            tuple(ExternalStorage.from_dict(item) for item in fields["storages"]),
            BackupPlan.from_dict(fields["update"]),
            BackupPlan.from_dict(fields["manual"]),
            string_tuple(fields["project_file"], "project file storages"),
            fields["keep_deleted_days"],
            fields["replace_local"],
        )

    def to_dict(self) -> dict:
        return {
            "storages": [storage.to_dict() for storage in self.storages],
            "update": self.update.to_dict(),
            "manual": self.manual.to_dict(),
            "project_file": list(self.project_file),
            "keep_deleted_days": self.keep_deleted_days,
            "replace_local": self.replace_local,
        }
