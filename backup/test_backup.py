"""Run inside the backup image. Only private temporary clusters and files are used."""

import errno
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import backup


class BackupTest(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.getenv("BACKUP_TEST_DIR"))))
        for key in ("ROOT", "UPLOADS"):
            directory = work / key
            directory.mkdir()
            self.enterContext(patch.object(backup, key, directory))
        db = self.enterContext(backup.temporary_postgres())
        self.enterContext(patch.dict(os.environ, db["env"], clear=True))
        subprocess.run(["psql", "-Xqw", "-v", "ON_ERROR_STOP=1", "-c", """
            CREATE TABLE file_pairs(pair_id int PRIMARY KEY, metadata_path text, data_path text);
            CREATE TABLE test_headers(pair_id int PRIMARY KEY, header jsonb);
            INSERT INTO file_pairs VALUES (1, 'uploads/test.json', 'uploads/data.mat');
            INSERT INTO test_headers VALUES (1, '{"device": "A"}');
        """], check=True, **db)
        (backup.UPLOADS / "test.json").write_text('{"device":"A"}')
        (backup.UPLOADS / "data.mat").write_bytes(b"measurement")
        (backup.UPLOADS / "legacy.txt").write_bytes(b"old file")

    def snapshot(self, keep=7):
        backup.run("now", None, 3600, keep)
        return next(backup.completed())

    def test_unchanged_files_link_without_live_reads_then_rotate(self):
        first, info = self.snapshot()
        self.assertEqual((info["linked"], info["copied"]), (0, 3))
        with patch.object(backup, "digest", wraps=backup.digest) as hashes:
            with patch.object(backup, "copy_upload", side_effect=AssertionError("unexpected copy")):
                second, info = self.snapshot()
            self.assertFalse(any(call.args[0].is_relative_to(backup.UPLOADS)
                                 for call in hashes.call_args_list))
        self.assertEqual((info["linked"], info["copied"]), (3, 0))
        self.assertFalse((first / "database.dump").samefile(second / "database.dump"))
        raw = second / "uploads/data.mat"
        self.assertTrue(raw.samefile(first / "uploads/data.mat"))
        self.assertFalse(raw.samefile(backup.UPLOADS / "data.mat"))

        (backup.UPLOADS / "data.mat").write_bytes(b"new content")
        (backup.UPLOADS / "new.bin").write_bytes(b"brand new")
        third, info = self.snapshot(keep=2)
        self.assertEqual((info["linked"], info["copied"]), (2, 2))
        self.assertFalse(first.exists())
        self.assertEqual(raw.read_bytes(), b"measurement")
        self.assertEqual((third / "uploads/data.mat").read_bytes(), b"new content")
        backup.run("verify", second.name, 3600, 2)

    def test_legacy_snapshot_reused_after_moving_paths(self):
        old, marker = self.snapshot()
        manifest = old / "checksums.jsonl"
        hashes = {key: sha for key, sha, _ in backup.manifest_rows(manifest, backup.FORMAT)}
        manifest.unlink()
        legacy = old / "checksums.json"
        legacy.write_text(json.dumps(hashes))
        marker.update(format=backup.LEGACY, sha256=backup.digest(legacy))
        (old / "verified.json").write_text(json.dumps(marker))
        backup.run("verify", old.name, 3600, 7)
        target = backup.UPLOADS / "pairs/ab/12"
        target.mkdir(parents=True)
        (backup.UPLOADS / "data.mat").rename(target / "data.mat")
        subprocess.run(["psql", "-Xqw", "-c",
                        "UPDATE file_pairs SET data_path='uploads/pairs/ab/12/data.mat'"], check=True)
        new, info = self.snapshot()
        self.assertEqual((info["linked"], info["copied"]), (3, 0))
        self.assertTrue((old / "uploads/data.mat").samefile(new / "uploads/pairs/ab/12/data.mat"))
        backup.run("verify", old.name, 3600, 7)

    def test_filesystem_without_hardlinks_falls_back_to_copy(self):
        original, _ = self.snapshot()
        with patch.object(os, "link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")):
            fresh, info = self.snapshot()
        self.assertEqual((info["linked"], info["copied"]), (0, 3))
        self.assertFalse((original / "uploads/data.mat").samefile(fresh / "uploads/data.mat"))

    def test_schedule_restore_retention_and_corruption(self):
        unrelated = backup.ROOT / "20000101T010000000000Z"
        unrelated.mkdir()
        backup.run("schedule", None, 3600, 1)
        original, info = next(backup.completed())
        self.assertEqual((info["pairs"], info["uploads"], info["unreferenced"]), (1, 3, 1))
        backup.run("schedule", None, 3600, 1)
        self.assertEqual(next(backup.completed())[0], original)
        with patch.dict(os.environ, {"PGHOST": "/no/live/server"}):
            backup.run("verify", original.name, 3600, 1)
        (original / "uploads" / "data.mat").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.run("verify", None, 3600, 1)
        with self.assertRaises(RuntimeError):
            backup.run("health", None, 3600, 1)
        backup.run("schedule", None, 3600, 1)
        backup.run("health", None, 3600, 1)
        self.assertFalse(original.exists())
        self.assertTrue(unrelated.is_dir())
        repaired, stats = next(backup.completed())
        self.assertEqual(stats["recopied"], 1)
        self.assertEqual((repaired / "uploads/data.mat").read_bytes(), b"measurement")

    def test_missing_data_or_different_header_preserves_last_good_backup(self):
        backup.run("now", None, 3600, 1)
        previous = list(backup.completed())
        (backup.UPLOADS / "test.json").write_text('{"device":"B"}')
        with self.assertRaisesRegex(ValueError, "Stored header"):
            backup.run("now", None, 3600, 1)
        (backup.UPLOADS / "data.mat").unlink()
        with self.assertRaisesRegex(ValueError, "missing upload"):
            backup.run("now", None, 3600, 1)
        self.assertEqual(list(backup.completed()), previous)
        self.assertFalse(any(backup.ROOT.glob(".partial-*")))


if __name__ == "__main__":
    unittest.main()
