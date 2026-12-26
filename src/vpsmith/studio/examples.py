"""The package examples that come with Studio."""

from pathlib import Path

from flask import current_app

from vpsmith.platform.manifest import ModulePackage, discover_packages


def examples() -> tuple[ModulePackage, ...]:
    return discover_packages(Path(current_app.config["VPSMITH_EXAMPLES_DIR"]))


def example(package_id: str) -> ModulePackage | None:
    return next((package for package in examples() if package.id == package_id), None)
