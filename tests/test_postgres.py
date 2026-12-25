import os
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import UploadFile

from app import database, main


@unittest.skipUnless(os.getenv("TEST_POSTGRES") == "1", "requires PostgreSQL and local example")
class InstrumentUploadTests(unittest.TestCase):
    def test_example(self):
        header = Path("data/example_instrument_upload.json").read_bytes()
        with closing(database.get_db_connection()) as conn, conn.cursor() as cur:
            # Keep all writes in one uncommitted transaction, including schema creation.
            schema = "upload_test_" + uuid4().hex
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(f"SET LOCAL search_path TO {schema}")
            cur.execute(Path("db/init.sql").read_text())
            migrations = sorted(main.MIGRATIONS.glob("*.sql"))
            for path in migrations:
                cur.execute(path.read_text())

            session = MagicMock()
            session.cursor = conn.cursor
            with tempfile.TemporaryDirectory() as tmp, patch.object(main, "UPLOAD_DIR", Path(tmp)), \
                    patch.object(database, "get_db_connection", return_value=session):
                result = main.upload_file_pair(
                    UploadFile(BytesIO(header), filename="test.json"),
                    UploadFile(BytesIO(b"sample"), filename="actual.csv"),
                )
                pair = result["pair_id"]
                row = main.test_detail(pair)
                self.assertEqual(row["experiment_name"], "2026-11-08_2_CompositeEIS.csv")
                self.assertEqual(row["data_filename"], "actual.csv")
                self.assertEqual(row["location"], "Lab 1")
                self.assertEqual(row["channel_number"], 2)
                self.assertEqual(row["log_separation"], 200)
                self.assertEqual(row["manufacturer"], "Samsung SDI")
                self.assertEqual(row["measured_at"].timestamp(), 1794129330)
                self.assertEqual(len(database.search_tests("Lars Eriksson", None, None, 25, 0)), 1)
                cur.execute("DELETE FROM test_details")
                for _ in range(2):
                    for path in migrations:
                        cur.execute(path.read_text())
                cur.execute("SELECT section, count(*) FROM test_parameters GROUP BY section")
                self.assertEqual(dict(cur.fetchall()), {"test_conditions": 4, "signal_parameters": 5})
                cur.execute("SELECT value, unit FROM test_parameters WHERE name='duration'")
                self.assertEqual(cur.fetchone(), (62.4, "s"))
                cur.execute("SELECT count(*) FROM test_device_attributes")
                self.assertEqual(cur.fetchone()[0], 8)
                cur.execute("DELETE FROM file_pairs")
                cur.execute("SELECT count(*) FROM test_parameters")
                self.assertEqual(cur.fetchone()[0], 0)
            conn.rollback()
