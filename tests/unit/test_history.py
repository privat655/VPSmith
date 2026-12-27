"""Activities: each run with the target steps it took, and Studio actions with their log."""

import json
import tempfile
import unittest
from pathlib import Path

from vpsmith.platform.history import (
    INTERRUPTED,
    LAST_ENTRY_WINDOW,
    HistoryEntry,
    append_history,
    clear_running,
    close_interrupted,
    last_entry,
    mark_running,
    read_history,
    record_action,
    runs,
)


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


class InterruptedTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def running(self, operation, package_id="app-y"):
        log = "logs/a.log"
        entry = HistoryEntry("a", operation, package_id, "1.0.0", "running", None, log, started_at=self.at("10:00:00"))
        mark_running(self.data, entry)

    def step(self, operation, started, package_id="app-y"):
        log = "logs/b.log"
        append_history(
            self.data,
            HistoryEntry("b", operation, package_id, "1.0.0", "success", 0, log, started_at=self.at(started)),
        )

    def at(self, time):
        return f"2026-10-28T{time}+00:00"

    def closed(self):
        before = len(read_history(self.data))
        close_interrupted(self.data)
        return [
            (entry["operation"], entry["package_id"], entry["status"]) for entry in read_history(self.data)[before:]
        ]

    def test_the_operation_of_a_dead_studio_fails_with_the_check_of_its_package(self):
        self.step("validate", "09:00:00")
        self.running("restore")
        self.step("stop", "10:00:01")
        self.assertEqual(self.closed(), [("restore", "app-y", "failed"), ("validate", "app-y", "failed")])
        self.assertEqual(last_entry(self.data)["error"], INTERRUPTED)
        self.assertEqual(self.closed(), [])  # once

    def test_of_all_packages_only_a_stopped_one_needs_a_new_check(self):
        self.running("snapshot-all", "project")
        for package_id in ("app-x", "app-y"):
            self.step("stop", "10:00:01", package_id)
        self.step("start", "10:00:02", "app-x")
        self.assertEqual(self.closed(), [("snapshot-all", "project", "failed"), ("validate", "app-y", "failed")])

    def test_reading_or_a_finished_operation_leaves_the_last_check_alone(self):
        self.running("logs")
        self.assertEqual(self.closed(), [("logs", "app-y", "failed")])
        self.running("restore")
        clear_running(self.data)
        self.assertEqual(self.closed(), [])

    def test_a_marker_that_was_cut_short_is_dropped(self):
        self.running("restore")
        (self.data / "history/running.json").write_text("{")
        self.assertEqual(self.closed(), [])
        self.assertFalse((self.data / "history/running.json").exists())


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
