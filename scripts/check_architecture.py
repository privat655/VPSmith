#!/usr/bin/env python3
import argparse
import ast
import sys
from pathlib import Path

FORBIDDEN_IMPORTS = {
    "paramiko",
    "asyncssh",
    "fabric",
    "ansible_runner",
    "sqlalchemy",
    "sqlite3",
}
RUNTIME_IMPORTS = {"podman", "kubernetes", "docker", "caddy", "authelia"}
NODE_PROJECT_FILES = {
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "vite.config.js",
    "vite.config.ts",
}
ROOT_LOCAL_TREE_EXCLUSIONS = {
    ".git",
    ".opencode",
    ".private",
    ".pytest_cache",
    ".venv",
    ".vpsmith",
    ".workspace",
    "coverage",
    "dist",
}
TREE_EXCLUSIONS = {"__pycache__"}
BUDGET_EXCLUDED_PARTS = {"tests", "test", "generated", "vendor", "node_modules", "__pycache__"}
DISABLED_ACCEPTANCE_MARKERS = (
    "pytest.skip(",
    "pytest.mark.skip",
    "pytest.mark.xfail",
    "unittest.skip",
    ".skipTest(",
)


def relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def text_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def imported_modules(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):  # `ast.parse` can also raise `UnicodeDecodeError`.
        return []
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def file_import_violations(path: Path, root: Path) -> list[str]:
    rel = relative(path, root)
    in_platform = path.is_relative_to(root / "src" / "vpsmith" / "platform")
    violations = []
    for module in imported_modules(path):
        top = module.split(".", 1)[0]
        if top in FORBIDDEN_IMPORTS:
            violations.append(f'ARCH001 {rel}: forbidden infrastructure import "{top}"')
        if in_platform and top in RUNTIME_IMPORTS:
            violations.append(f'ARCH002 {rel}: runtime-specific platform import "{top}"')
    return violations


def import_violations(root: Path) -> list[str]:
    src_root = root / "src" / "vpsmith"
    if not src_root.exists():
        return []
    violations = []
    for path in sorted(src_root.rglob("*.py")):
        violations += file_import_violations(path, root)
    return violations


def node_project_violations(root: Path) -> list[str]:
    violations = []
    for current, directories, filenames in root.walk(top_down=True):
        exclusions = TREE_EXCLUSIONS
        if current == root:
            exclusions = exclusions | ROOT_LOCAL_TREE_EXCLUSIONS
        directories[:] = sorted(name for name in directories if name not in exclusions)
        if "node_modules" in directories:
            path = current / "node_modules"
            violations.append(f"ARCH003 {relative(path, root)}: Node dependency tree is forbidden")
            directories.remove("node_modules")
        violations += [
            f"ARCH003 {relative(current / filename, root)}: Node/SPA project file is forbidden"
            for filename in sorted(filenames)
            if filename in NODE_PROJECT_FILES
        ]
    return violations


def acceptance_violations(root: Path) -> list[str]:
    acceptance_root = root / "tests" / "acceptance"
    if not acceptance_root.exists():
        return []
    violations = []
    for path in sorted(acceptance_root.rglob("*.py")):
        text = text_or_empty(path)
        violations += [
            f'ACCEPT001 {relative(path, root)}: disabled acceptance test marker "{marker}"'
            for marker in DISABLED_ACCEPTANCE_MARKERS
            if marker in text
        ]
    return violations


def architecture_violations(root: Path) -> list[str]:
    return import_violations(root) + node_project_violations(root) + acceptance_violations(root)


def is_budget_file(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    if any(part in BUDGET_EXCLUDED_PARTS for part in rel.parts):
        return False
    return path.is_file()


def code_line_count(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _count_lines(roots, root: Path) -> int:
    files = (
        path
        for budget_root in roots
        if budget_root.exists()
        for path in budget_root.rglob("*")
        if is_budget_file(path, root)
    )
    return sum(code_line_count(text_or_empty(path)) for path in files)


def production_lines(root: Path) -> int:
    return _count_lines((root / "src" / "vpsmith", root / "automation"), root)


def reference_lines(root: Path) -> int:
    return _count_lines(
        (root / "src" / "vpsmith", root / "automation", root / "packages-examples"),
        root,
    )


def check(root: Path) -> int:
    root = root.resolve()
    violations = architecture_violations(root)
    common_lines = production_lines(root)
    total_lines = reference_lines(root)
    if violations:
        for violation in violations:
            print(violation, file=sys.stderr)
        return 1
    print(
        "architecture check passed: "
        f"common production lines={common_lines}; "
        f"reference implementation lines={total_lines}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Check VPSmith architecture guardrails")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    return check(args.root)


if __name__ == "__main__":
    raise SystemExit(main())
