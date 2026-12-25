import subprocess
import sys
import tempfile
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check_architecture.py"


def _run(root: Path):
    return subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(root)],
        text=True,
        capture_output=True,
        check=False,
    )


def _write(root: Path, relative: str, text: str):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_architecture_reports_common_and_reference_implementation_budgets():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write(root, "src/vpsmith/platform/core.py", "value = 1\n")
        _write(root, "packages-examples/example/module.yaml", "schema: 1\n")
        result = _run(root)
        assert result.returncode == 0, result.stderr
        assert "common production lines=1" in result.stdout
        assert "reference implementation lines=2" in result.stdout


def test_disabled_acceptance_tests_are_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write(root, "tests/acceptance/test_release.py", "import pytest\npytest.skip('not ready')\n")
        result = _run(root)
        assert result.returncode != 0
        assert "ACCEPT001" in result.stderr
        assert "tests/acceptance/test_release.py" in result.stderr
