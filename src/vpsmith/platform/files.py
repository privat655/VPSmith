"""Crash-safe private file replacement shared by every persisted project artifact."""

import os
import tempfile
from pathlib import Path


def replace_durably(source: Path, destination: Path) -> None:
    """Make ``source`` (same file system) the 0600 ``destination`` so a crash leaves old or new, never partial."""
    descriptor = os.open(source, os.O_RDONLY)
    try:
        os.fchmod(descriptor, 0o600)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(source, destination)
    sync_directory(Path(destination).parent)


def write_durably(destination: Path, data: bytes) -> None:
    destination = Path(destination)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        replace_durably(Path(temporary), destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
