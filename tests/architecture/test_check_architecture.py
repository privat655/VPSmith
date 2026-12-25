import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check_architecture.py"


class ArchitectureCheckTests(unittest.TestCase):
    def run_check(self, root: Path):
        return subprocess.run(
            [sys.executable, str(CHECKER), "--root", str(root)],
            text=True,
            capture_output=True,
            check=False,
        )

    def write(self, root: Path, relative: str, text: str):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_forbidden_python_imports_report_path_and_rule(self):
        forbidden = [
            "paramiko",
            "asyncssh",
            "fabric",
            "ansible_runner",
            "sqlalchemy",
            "sqlite3",
        ]
        for module in forbidden:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.write(root, "src/vpsmith/platform/bad.py", f"import {module}\n")
                result = self.run_check(root)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("src/vpsmith/platform/bad.py", result.stderr)
                self.assertIn("ARCH001", result.stderr)
                self.assertIn(module, result.stderr)

    def test_runtime_specific_platform_import_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root, "src/vpsmith/platform/runtime.py", "from podman import PodmanClient\n")
            result = self.run_check(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ARCH002", result.stderr)
            self.assertIn("podman", result.stderr)

    def test_node_project_and_node_modules_are_blocked(self):
        for relative in ("package.json", "ui/node_modules/react/index.js"):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.write(root, relative, "{}\n")
                result = self.run_check(root)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ARCH003", result.stderr)
                self.assertIn(relative.split("/")[0], result.stderr)

    def test_local_tool_and_runtime_directories_are_not_product_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in (".opencode", ".private", ".venv", ".vpsmith"):
                self.write(root, f"{directory}/node_modules/tool/index.js", "export {}\n")
                self.write(root, f"{directory}/package.json", "{}\n")
            result = self.run_check(root)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_budget_is_reported_informationally_without_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "\n".join(f"value_{i} = {i}" for i in range(6001)) + "\n"
            self.write(root, "src/vpsmith/platform/big.py", body)
            result = self.run_check(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("6001", result.stdout)

    def test_budget_ignores_tests_generated_vendor_comments_and_empty_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ignored = "\n".join(f"ignored_{i} = {i}" for i in range(3100)) + "\n"
            self.write(root, "src/vpsmith/tests/ignored.py", ignored)
            self.write(root, "src/vpsmith/generated/ignored.py", ignored)
            self.write(root, "automation/vendor/ignored.yml", ignored)
            self.write(root, "src/vpsmith/platform/real.py", "# comment\n\nvalue = 1\n")
            result = self.run_check(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("common production lines=1", result.stdout)


if __name__ == "__main__":
    unittest.main()
