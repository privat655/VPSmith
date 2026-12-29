"""An external storage in memory. It does the restic steps that Studio gives to the target, and the work of the station."""

import json
import uuid
from dataclasses import dataclass, field

from vpsmith.platform.external import ExternalError

KEY = "synthetic-key"


@dataclass
class Bucket:
    snapshots: list[dict] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    opened: set[str] = field(default_factory=set)  # the projects with a repository
    offline: bool = False
    foreign: bool = False  # a different project with the same name has the repository
    size: int = 1000


class FakeStore:
    """`ExternalStore` on a `Bucket`. A different key than `KEY` has no access."""

    def __init__(self, access, bucket: Bucket):
        self.access, self.bucket = access, bucket

    def check_access(self):
        if self.bucket.offline:
            raise self.access.error("dial tcp: lookup storage.example: no such host")
        if self.access.key != KEY:
            raise self.access.error("AccessDenied: Access Denied")

    def open_repository(self):
        self.check_access()
        if self.bucket.foreign:
            raise ExternalError(
                f"The bucket already has backups of a different project with the name {self.access.project}. "
                "Use a different bucket."
            )
        self.bucket.opened.add(self.access.project)

    def snapshots(self):
        self.check_access()
        return json.loads(json.dumps(self.bucket.snapshots))

    def forget(self, snapshot_ids):
        self.check_access()
        self.bucket.snapshots = [item for item in self.bucket.snapshots if item["id"] not in snapshot_ids]

    def archive_command(self, snapshot_id):
        return ["printf", f"archive {snapshot_id}"], {}

    def add_project_file(self, project_file):
        self.check_access()
        name = f"20260101T0000{len(self.bucket.files):02}Z-{uuid.uuid4().hex[:8]}.vpsmith.age"
        self.bucket.files[f"{self.access.project}/project/{name}"] = project_file.read_bytes()

    def project_files(self):
        self.check_access()
        found = {}
        for path in sorted(self.bucket.files, reverse=True):
            found.setdefault(path.split("/")[0], []).append(path)
        return found

    def fetch_project_file(self, path, destination):
        destination.write_bytes(self.bucket.files[path])


def _values(argv, flag):
    return [argv[index + 1] for index, part in enumerate(argv) if part == flag]


def restic(bucket: Bucket, argv: list[str]) -> None:
    """Do one step of the target. Only the parts that Studio relies on."""
    command = argv[argv.index("restic") + 1]
    tags = _values(argv, "--tag")
    if command == "backup":
        paths = [part for part in argv if part.startswith("/")]
        summary = {"total_bytes_processed": bucket.size}
        bucket.snapshots.append({"id": uuid.uuid4().hex, "tags": tags, "paths": paths, "summary": summary})
    elif command == "tag":
        for item in bucket.snapshots:
            if tags[0] in item["tags"]:
                item["tags"] = [tag for tag in item["tags"] if tag not in _values(argv, "--remove")]
    elif command == "forget":
        ids = {part for part in argv if len(part) == 32}
        bucket.snapshots = [
            item for item in bucket.snapshots if item["id"] not in ids and not (tags and tags[0] in item["tags"])
        ]
    elif command == "restore" and argv[argv.index("restore") + 1] not in {item["id"] for item in bucket.snapshots}:
        raise ExternalError("Fatal: no matching ID found")


def on_target(buckets: dict[str, Bucket], calls: list | None = None, fails=lambda argv: False):
    """The playbook `external.yml` for `ExternalBackups`: `buckets` by the endpoint of their storage."""

    def play(values, keys):
        bucket = next(item for endpoint, item in buckets.items() if endpoint in values["vpsmith_external_repository"])
        for step in map(json.loads, values["vpsmith_external_steps"]):
            if calls is not None:
                calls.append(step["argv"])
            if bucket.offline or fails(step["argv"]):
                raise ExternalError("dial tcp: i/o timeout")
            if "restic" in step["argv"]:
                restic(bucket, step["argv"])

    return play
