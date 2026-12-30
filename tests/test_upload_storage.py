import errno
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import upload_storage as storage


class ShardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "uploads"
        self.token = uuid4().hex

    def test_paths_stay_together(self):
        folder = self.root / "pairs" / self.token[:2] / self.token[2]
        self.assertEqual(storage.pair_paths(self.root, self.token), (
            folder / (self.token + "_header.json"), folder / (self.token + "_data.bin")))
        self.assertTrue(folder.is_dir())
        with self.assertRaises(ValueError):
            storage.pair_paths(self.root, "../" + self.token)

    @unittest.skipIf(os.name == "nt", "requires symlink permissions")
    def test_rejects_redirected_bucket(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        pairs = self.root / "pairs"
        pairs.mkdir(parents=True)
        (pairs / self.token[:2]).symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            storage.pair_paths(self.root, self.token)
        self.assertEqual(list(outside.iterdir()), [])


@unittest.skipUnless(os.getenv("TEST_POSTGRES") == "1", "requires PostgreSQL")
class StorageMigrationTests(unittest.TestCase):
    def setUp(self):
        from app.database import get_db_connection

        self.conn = self.enterContext(closing(get_db_connection()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "uploads"
        old = self.root / "pairs"
        old.mkdir(parents=True)
        self.token, self.pk = uuid4().hex, str(uuid4())
        self.metadata = old / (self.token + "_header.json")
        self.data = old / (self.token + "_data.bin")
        self.metadata.write_bytes(b'{"a":1}')
        self.data.write_bytes(b"data")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SET search_path = pg_temp")
            cur.execute("CREATE TEMP TABLE file_pairs(pair_id uuid PRIMARY KEY, metadata_path text, data_path text)")
            cur.execute("INSERT INTO file_pairs VALUES (%s, %s, %s), (gen_random_uuid(), 'flat.json', 'flat.bin')",
                        (self.pk, str(self.metadata), str(self.data)))

    def paths(self):
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SELECT metadata_path, data_path FROM file_pairs WHERE pair_id=%s", (self.pk,))
            return tuple(map(Path, cur.fetchone()))

    def test_dry_run_apply_and_rerun(self):
        orphan = self.data.with_name(uuid4().hex + "_data.bin")
        orphan.write_bytes(b"untracked")
        self.assertEqual(storage.organize(self.conn, self.root), 1)
        self.assertEqual(self.paths(), (self.metadata, self.data))
        self.assertFalse(any(p.is_dir() for p in self.data.parent.iterdir()))
        self.assertEqual(storage.organize(self.conn, self.root, apply=True), 1)
        self.assertEqual(self.paths(), storage.pair_paths(self.root, self.token))
        self.assertEqual([p.read_bytes() for p in self.paths()], [b'{"a":1}', b"data"])
        self.assertFalse(self.metadata.exists() or self.data.exists())
        self.assertEqual(storage.organize(self.conn, self.root, apply=True), 0)
        self.assertEqual(orphan.read_bytes(), b"untracked")

    def test_conflict_leaves_sources_and_database_untouched(self):
        _, target = storage.pair_paths(self.root, self.token)
        target.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "contents differ"):
            storage.organize(self.conn, self.root, apply=True)
        self.assertEqual(self.paths(), (self.metadata, self.data))
        self.assertEqual(self.metadata.read_bytes(), b'{"a":1}')
        self.assertEqual(self.data.read_bytes(), b"data")
        self.assertEqual(target.read_bytes(), b"other")

    def test_failed_sql_and_copy_fallback_retry(self):
        import psycopg2

        with self.conn, self.conn.cursor() as cur:
            cur.execute("ALTER TABLE file_pairs ADD CONSTRAINT old CHECK (length(metadata_path) <= %s)",
                        (len(str(self.metadata)),))
        with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "No hardlinks")):
            with self.assertRaises(psycopg2.IntegrityError):
                storage.organize(self.conn, self.root, apply=True)
        self.assertEqual(self.paths(), (self.metadata, self.data))
        self.assertEqual(self.data.read_bytes(), b"data")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("ALTER TABLE file_pairs DROP CONSTRAINT old")
        self.assertEqual(storage.organize(self.conn, self.root, apply=True), 1)
        self.assertEqual(self.paths()[1].read_bytes(), b"data")
