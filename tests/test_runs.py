import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import main

if __package__:
    from . import test_postgres
else:
    import test_postgres


START = datetime(2024, 10, 29, 13, tzinfo=timezone.utc)


@unittest.skipUnless(os.getenv("TEST_POSTGRES") == "1", "requires PostgreSQL")
class AutomaticRunTests(unittest.TestCase):
    # Share the rolled-back schema and upload helpers without inheriting the other test cases.
    setUp = test_postgres.InstrumentUploadTests.setUp
    save_header = test_postgres.InstrumentUploadTests.save_header

    def record(self, seconds, *, cell="Cell A", tester="SB3a", channel=1, duration=None, end=False):
        test = {}
        if seconds is not None:
            test["start_time"] = (START + timedelta(seconds=seconds)).isoformat()
        if channel is not None:
            test["channel_number"] = channel
        if duration is not None:
            test["signal_parameters"] = {"duration": {"value": duration, "unit": "s"}}
        test["test_conditions"] = {"end_voltage": {"value": 2.8 if end else 3.5, "unit": "V"}}
        device = {"device_label": cell, "family": {"manufacturer": "Lab"}}
        return self.save_header(device, test, tester, is_run_end=end)

    def assert_members(self, run_id, *expected, **filters):
        page = main.list_tests(run_id=run_id, **filters)
        self.assertFalse(page["has_more"])
        self.assertCountEqual([row["pair_id"] for row in page["tests"]], expected)

    def test_idle_time_starts_after_duration_and_includes_exactly_ten_minutes(self):
        first = self.record(0, duration=120)
        second = self.record(720, duration=45)
        third = self.record(1366)
        self.assert_members(first, first, second)
        self.assert_members(third, third)
        result = main.runs()
        self.assertEqual(result["inactivity_minutes"], 10)
        self.assertFalse(result["has_more"])
        recent, earlier = result["runs"]
        self.assertEqual(recent["measurement_count"], 1)
        self.assertEqual(earlier["measurement_count"], 2)
        self.assertEqual(earlier["started_at"], START)
        self.assertEqual(earlier["last_measured_at"], START + timedelta(seconds=720))
        self.assertEqual(earlier["finished_at"], START + timedelta(seconds=765))
        self.assertEqual(earlier["status"], "inferred")
        for pair in (first, second):
            row = main.test_detail(pair)
            self.assertEqual(row["run_id"], earlier["run_id"])
            self.assertEqual(row["run_status"], "inferred")
            self.assertIsNone(row["run_ended_at"])
            self.assertIsNone(row["run_end_voltage"])

    def test_late_measurement_merges_runs_and_late_marker_splits_them_again(self):
        first, last = self.record(0), self.record(1140)
        self.assertEqual(len(main.runs()["runs"]), 2)
        bridge = self.record(570)
        self.assertEqual(len(main.runs()["runs"]), 1)
        # A bookmark made before the merge still resolves through its original member.
        self.assert_members(last, first, bridge, last)
        marker = self.record(630, end=True)
        self.assert_members(first, first, bridge, marker)
        self.assert_members(bridge, first, bridge, comparison_only=True)
        self.assert_members(last, last)
        completed, = main.runs("status:completed")["runs"]
        self.assertEqual(completed["run_id"], marker)
        self.assertEqual(completed["run_ended_at"], START + timedelta(seconds=630))
        self.assertEqual((completed["measurement_count"], completed["plottable_count"]), (2, 2))
        self.assertEqual(main.test_detail(first)["run_end_voltage"], {"value": 2.8, "unit": "V"})

    def test_delayed_final_state_only_closes_the_latest_run(self):
        marker = self.record(3600, end=True)
        earlier = self.record(0)
        latest = self.record(900)
        following = self.record(3601)
        self.assert_members(earlier, earlier)
        self.assert_members(marker, latest, marker)
        self.assert_members(following, following)
        self.assertEqual(main.test_detail(latest)["run_status"], "completed")
        self.assertEqual(main.test_detail(earlier)["run_status"], "inferred")

    def test_tester_channels_and_battery_replacement(self):
        first = self.record(0)
        other_channel = self.record(60, cell="Cell B", channel=2)
        other_tester = self.record(120, cell="Cell C", tester="SB3b")
        last = self.record(240)
        self.assert_members(first, first, last)
        interrupted = self.record(180, cell="Cell D")
        for pair in (first, other_channel, other_tester, interrupted, last):
            self.assert_members(pair, pair)
        battery = main.test_detail(first)["battery_id"]
        scoped = main.runs(battery_id=battery)
        self.assertEqual(len(scoped["runs"]), 2)
        self.assertEqual(scoped["runs"], main.runs('battery:"Cell A" AND tester:SB3a')["runs"])
        page = main.runs("provider:Lab AND instrument:Clarity AND channel:1", limit=1)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["runs"][0]["device_label"], "Cell A")
        second = main.runs("channel:1", offset=1, limit=1)
        self.assertEqual(second["runs"][0]["device_label"], "Cell D")

    def test_missing_time_or_tester_does_not_merge_unknown_measurements(self):
        for pair in (self.record(None), self.record(0, tester=""), self.record(10, tester=" ")):
            self.assertIsNone(main.test_detail(pair)["run_id"])
        orphan = self.record(25, cell="Other", end=True)
        self.assert_members(orphan, orphan)
        self.assertEqual(main.runs()["runs"], [])

    def test_recent_measurement_is_active_without_a_marker_or_channel(self):
        self.cur.execute("SELECT CURRENT_TIMESTAMP")
        now, = self.cur.fetchone()
        pair = self.save_header({"device_label": "Online"}, {"start_time": now.isoformat()})
        active, = main.runs("status:active")["runs"]
        self.assertEqual(main.test_detail(pair)["run_status"], "active")
        self.assertIsNone(active["channel_number"])
        self.assertIsNone(active["run_ended_at"])

    def test_whole_sweep_comparison_across_cursor_pages(self):
        ids = [self.record(i * 49, channel=None) for i in range(107)]
        run, = main.runs()["runs"]
        self.assertEqual((run["measurement_count"], run["plottable_count"]), (107, 107))
        scope = {"run_id": ids[52], "comparison_only": True, "limit": 100}
        first = main.list_tests(**scope)
        self.assertTrue(first["has_more"])
        second = main.list_tests(**scope, after_id=first["tests"][-1]["pair_id"])
        self.assertFalse(second["has_more"])
        self.assertEqual([row["pair_id"] for row in first["tests"] + second["tests"]], sorted(ids))

    def test_threshold_change_recalculates_existing_runs_and_new_arrivals(self):
        first, second = self.record(0), self.record(660)
        self.assert_members(first, first)
        self.cur.execute("UPDATE run_settings SET inactivity_minutes = 12")
        self.assert_members(first, first, second)
        third = self.record(1380)
        self.assert_members(second, first, second, third)
        self.cur.execute("UPDATE run_settings SET inactivity_minutes = 10")
        for pair in (first, second, third):
            self.assert_members(pair, pair)

    def test_changing_a_timestamp_or_removing_a_marker_repairs_the_neighbors(self):
        first, second = self.record(0), self.record(1800)
        marker = self.record(120, end=True)
        self.cur.execute("UPDATE file_pairs SET measured_at = %s WHERE pair_id = %s",
                         (START + timedelta(seconds=180), second))
        self.assert_members(first, first, marker)
        self.assert_members(second, second)
        self.cur.execute("DELETE FROM file_pairs WHERE pair_id = %s", (marker,))
        self.assert_members(first, first, second)
        self.assertIsNone(main.test_detail(first)["run_end_voltage"])

    def test_non_mat_measurements_count_but_are_skipped_when_plotting(self):
        first, second = self.record(0), self.record(100)
        self.cur.execute("UPDATE test_headers SET data_filename = 'test.csv' WHERE pair_id = %s", (second,))
        run, = main.runs()["runs"]
        self.assertEqual((run["measurement_count"], run["plottable_count"]), (2, 1))
        self.assert_members(second, first, comparison_only=True)

    def test_upgrade_groups_existing_measurements_and_is_repeatable(self):
        # Create a pre-grouping catalog inside the same disposable transaction.
        schema = "before_runs_" + uuid4().hex
        self.cur.execute(f"CREATE SCHEMA {schema}")
        self.cur.execute(f"SET LOCAL search_path TO {schema}")
        self.cur.execute(Path("db/init.sql").read_text())
        for migration in self.migrations:
            if migration.name < "008":
                self.cur.execute(migration.read_text())
        first, second, third = self.record(0), self.record(60), self.record(960)
        for _ in range(2):
            for migration in self.migrations:
                self.cur.execute(migration.read_text())
            self.assert_members(first, first, second)
            self.assert_members(third, third)
            self.assertEqual(len(main.runs()["runs"]), 2)
