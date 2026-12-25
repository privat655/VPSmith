"""Activities: each run with the target steps it took, and Studio actions with their log."""

import json
import tempfile
import unittest
from pathlib import Path

from vpsmith.platform.history import LAST_ENTRY_WINDOW, last_entry, read_history, record_action, runs


def entry(operation, started=None, package_id="app-y"):
    return {
        "operation": operation,
        "package_id": package_id,
        "started_at": None if started is None else f"2026-10-28T{started}+00:00",
    }


def shape(rows):
    return [(row["operation"], [step["operation"] for step in steps]) for row, steps in rows]


class RunTests(unittest.TestCase):
    def test_a_run_takes_the_steps_that_ran_within_it(self):
        entries = [
            entry("validate", "09:00:00"),  # a check of one step is its own entry
            entry("stop", "10:00:01"),
            entry("start", "10:00:02"),
            entry("validate", "10:00:03.500000"),
            entry("release", "10:00:04", package_id="app-z"),  # a Studio action meanwhile is no step
            entry("snapshot", "10:00:00"),  # the run started first and was written last
            entry("apply", "11:00:00"),
        ]
        self.assertEqual(
            shape(runs(entries)),
            [("validate", []), ("release", []), ("snapshot", ["stop", "start", "validate"]), ("apply", [])],
        )

    def test_entries_without_a_start_stay_apart(self):
        legacy = [entry("validate"), entry("apply"), entry("restore", "10:00:00")]
        self.assertEqual(shape(runs(legacy)), [("validate", []), ("apply", []), ("restore", [])])
        unparsable = [{**entry("stop"), "started_at": "yesterday"}, entry("restore", "10:00:00")]
        self.assertEqual(shape(runs(unparsable)), [("stop", []), ("restore", [])])

    def test_a_run_with_steps_is_never_taken_by_a_later_one(self):
        entries = [entry("validate", "10:00:01"), entry("apply", "10:00:00"), entry("restore", "09:59:59")]
        self.assertEqual(shape(runs(entries)), [("apply", ["validate"]), ("restore", [])])


class ActionTests(unittest.TestCase):
    def test_a_studio_action_is_recorded_with_its_log(self):
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record_action(data_dir, "release", "Freigabe vpsmith/app-y/1.0.0\n", package=("app-y", "1.0.0"))
        record_action(data_dir, "retarget", "Neuer Server\n")
        release, retarget = read_history(data_dir)
        self.assertEqual(
            (release["operation"], release["package_id"], release["package_version"], release["status"]),
            ("release", "app-y", "1.0.0", "success"),
        )
        self.assertEqual((data_dir / release["log_path"]).read_text(encoding="utf-8"), "Freigabe vpsmith/app-y/1.0.0\n")
        self.assertEqual((retarget["package_id"], retarget["package_version"]), ("project", "unknown"))
        self.assertEqual(shape(runs([release, retarget])), [("release", []), ("retarget", [])])


class LastEntryTests(unittest.TestCase):
    def test_the_newest_entry_is_read_from_the_end_of_a_long_history(self):
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertIsNone(last_entry(data_dir))
        path = data_dir / "history" / "operations.jsonl"
        path.parent.mkdir()
        lines = (json.dumps({**entry("release"), "package_version": f"1.0.{number}"}) for number in range(3000))
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        self.assertGreater(path.stat().st_size, LAST_ENTRY_WINDOW)  # well beyond the window the header reads
        self.assertEqual(last_entry(data_dir), read_history(data_dir)[-1])
        # A line cut off by a crash is skipped like read_history skips it.
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"operation": "rele')
        self.assertEqual(last_entry(data_dir)["package_version"], "1.0.2999")


if __name__ == "__main__":
    unittest.main()
