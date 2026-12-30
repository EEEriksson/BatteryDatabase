import os
import unittest
from uuid import uuid4

from fastapi import HTTPException

from app import main

if __package__:
    from . import test_runs
else:
    import test_runs


@unittest.skipUnless(os.getenv("TEST_POSTGRES") == "1", "requires PostgreSQL")
class ManualRunTests(unittest.TestCase):
    setUp = test_runs.AutomaticRunTests.setUp
    save_header = test_runs.AutomaticRunTests.save_header
    record = test_runs.AutomaticRunTests.record
    assert_members = test_runs.AutomaticRunTests.assert_members

    def edit(self, run_id, action, target, *, version=None):
        if version is None:
            version = main.run_editor(run_id)["version"]
        return main.edit_run(run_id, main.RunEdit(version=version, action=action, target_id=target))

    def reject(self, run_id, action, target):
        with self.assertRaises(HTTPException) as error:
            self.edit(run_id, action, target)
        self.assertIn(error.exception.status_code, (400, 404, 409, 422))

    def test_paginated_split_before_measurement_and_restore(self):
        first, second, third, fourth = [self.record(i * 60) for i in range(4)]
        page = main.run_editor(first, limit=2)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["measurement_count"], 4)
        tail = main.run_editor(first, offset=2, limit=2)
        self.assertFalse(tail["has_more"])
        self.assertEqual([(r["position"], r["pair_id"]) for r in tail["measurements"]],
                         [(3, third), (4, fourth)])
        self.edit(first, "split", third, version=tail["version"])
        self.assert_members(first, first, second)
        self.assert_members(third, third, fourth, comparison_only=True)
        self.assertEqual(main.test_detail(fourth)["run_id"], third)
        self.assertEqual(main.run_editor(first)["next"]["run_id"], third)
        right = main.run_editor(third)
        self.assertEqual(right["previous"]["run_id"], first)
        self.assertEqual(right["measurements"][0]["correction"], "split")
        self.assertEqual(right["corrections"][0]["pair_id"], third)
        self.assertEqual(main.runs()["runs"][0]["correction_count"], 1)
        self.edit(third, "reset", third)
        self.assert_members(third, first, second, third, fourth)
        self.assertEqual(main.runs()["runs"][0]["correction_count"], 0)

    def test_merge_older_with_newer_and_restore_after_late_upload(self):
        first, second = self.record(0), self.record(3600)
        self.edit(first, "merge", second)
        self.assert_members(second, first, second)
        late = self.record(1800)
        self.assert_members(first, first, late, second)
        change, = main.run_editor(first)["corrections"]
        self.assertEqual((change["action"], change["pair_id"]), ("merge", second))
        self.edit(first, "reset", second)
        for pair in (first, late, second):
            self.assert_members(pair, pair)

    def test_split_and_merge_survive_reindex_migration_and_threshold_changes(self):
        first, second, third = self.record(0), self.record(60), self.record(2400)
        self.edit(first, "split", second)
        self.edit(third, "merge", second)
        self.cur.execute("UPDATE test_headers SET header = header WHERE pair_id = %s", (second,))
        for migration in self.migrations:
            self.cur.execute(migration.read_text())
        self.cur.execute("UPDATE run_settings SET inactivity_minutes = 15")
        self.assert_members(first, first)
        self.assert_members(second, second, third)
        self.assertEqual({(r["pair_id"], r["action"]) for r in main.run_editor(second)["corrections"]},
                         {(second, "split"), (third, "merge")})
        self.edit(second, "reset", second)
        self.assert_members(first, first, second, third)
        self.edit(first, "reset", third)
        self.assert_members(second, first, second)
        self.assert_members(third, third)

    def test_splitting_a_previously_merged_gap_keeps_intervening_uploads_together(self):
        first, last = self.record(0), self.record(3600)
        self.edit(first, "merge", last)
        middle = self.record(1800)
        self.edit(first, "split", last)
        self.assert_members(first, first, middle)
        self.assert_members(last, last)
        self.edit(first, "reset", middle)
        self.assert_members(first, first)
        self.assert_members(middle, middle)

    def test_stale_merge_cannot_absorb_new_measurements_on_the_neighbor(self):
        first, second = self.record(0), self.record(3600)
        preview = main.run_editor(first)
        third = self.record(3650)
        with self.assertRaises(HTTPException) as error:
            self.edit(first, "merge", second, version=preview["version"])
        self.assertEqual(error.exception.status_code, 409)
        self.assert_members(first, first)
        self.assert_members(second, second, third)

    def test_completed_run_keeps_final_state_only_on_the_last_part(self):
        first, second = self.record(0), self.record(300)
        ending = self.record(350, end=True)
        following = self.record(400)
        editor = main.run_editor(ending)
        self.assertEqual([m["pair_id"] for m in editor["measurements"]], [first, second])
        self.assertIsNone(editor["next"])
        self.assertIsNone(main.run_editor(following)["previous"])
        self.reject(ending, "split", ending)
        self.reject(ending, "merge", following)
        self.reject(following, "merge", ending)
        self.edit(ending, "split", second)
        self.assert_members(ending, second, ending)
        self.assertIsNone(main.test_detail(first)["run_end_voltage"])
        self.assertEqual(main.test_detail(second)["run_end_voltage"], {"value": 2.8, "unit": "V"})
        self.edit(ending, "reset", second)
        self.assert_members(ending, first, second, ending)
        self.assert_members(following, following)

    def test_new_final_state_breaks_manual_merge(self):
        first, second = self.record(0), self.record(1800)
        self.edit(second, "merge", first)
        ending = self.record(300, end=True)
        self.assert_members(ending, first, ending)
        self.assert_members(second, second)
        self.reject(second, "merge", ending)

    def test_invalid_targets_cannot_change_grouping(self):
        first, second = self.record(0), self.record(30)
        next_run, distant = self.record(1200), self.record(2500)
        self.reject(first, "split", first)
        self.reject(first, "split", next_run)
        self.reject(first, "merge", first)
        self.reject(first, "merge", distant)
        self.reject(first, "merge", uuid4())
        self.edit(first, "split", second)
        self.reject(first, "reset", second)
        for pair in (first, second, next_run, distant):
            self.assert_members(pair, pair)

    def test_merge_cannot_cross_batteries_testers_or_channels(self):
        first = self.record(0)
        other_tester = self.record(60, tester="Different")
        other_channel = self.record(120, channel=2)
        different_cell = self.record(180, cell="Cell B")
        last = self.record(240)
        self.assertIsNone(main.run_editor(first)["next"])
        self.assertIsNone(main.run_editor(last)["previous"])
        for other in (other_tester, other_channel, different_cell, last):
            self.reject(first, "merge", other)
            self.assert_members(other, other)
        self.assert_members(first, first)

    def test_stale_preview_refuses_split_after_another_upload(self):
        first, second = self.record(0), self.record(180)
        version = main.run_editor(first)["version"]
        arrived = self.record(90)
        with self.assertRaises(HTTPException) as error:
            self.edit(first, "split", second, version=version)
        self.assertEqual(error.exception.status_code, 409)
        self.assert_members(first, first, arrived, second)
        self.assertEqual(main.run_editor(first)["corrections"], [])
