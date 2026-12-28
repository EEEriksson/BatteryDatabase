import json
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
                self.assertEqual(cur.fetchone()[0], len(json.loads(header)["device"]["attributes"]))
                cur.execute("DELETE FROM file_pairs")
                cur.execute("SELECT count(*) FROM test_parameters")
                self.assertEqual(cur.fetchone()[0], 0)
                sample = Path("data/SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat")
                if sample.exists():
                    with sample.open("rb") as stream:
                        pair = main.upload_mat(UploadFile(stream, filename=sample.name))["pair_id"]
                    row = main.test_detail(pair)
                    self.assertEqual(row["batch"], "GJ3T")
                    self.assertEqual(row["device_serial_number"], "2")
                    self.assertEqual(row["log_separation"], 200)
                    self.assertEqual(row["data_filename"], sample.name)
                    self.assertEqual(Path(main.download(pair, "data").path).read_bytes(), sample.read_bytes())
                    generated = json.loads(Path(main.download(pair, "header").path).read_bytes())
                    self.assertEqual(generated, row["header"])

                    charge = sample.name.replace("I2-Lix2", "I0.2c-Lix2io")
                    files = [UploadFile(BytesIO(sample.read_bytes()), filename=name)
                             for name in (sample.name, "invalid.mat", charge)]
                    batch = main.upload_mat_files(
                        files, procedure_name="OCV Scan", location="Lab 1", operator="Lars Eriksson",
                        project="Batch A", description="First test", comment="Noise levels",
                    )["results"]
                    self.assertEqual([item["status"] for item in batch], ["success", "error", "success"])
                    self.assertEqual(batch[1]["filename"], "invalid.mat")
                    for item, direction, procedure in (
                        (batch[0], "Discharge EIS", "OCV Scan"),
                        (batch[2], "Charge EIS", "In Operando Scan"),
                    ):
                        row = main.test_detail(item["pair_id"])
                        self.assertEqual(row["test_type"], direction)
                        self.assertEqual(row["procedure_name"], procedure)
                        self.assertEqual(row["operator_name"], "Lars Eriksson")
                        self.assertEqual(row["location"], "Lab 1")
                        self.assertEqual(row["project"], "Batch A")
                        self.assertEqual(row["description"], "First test")
                        self.assertEqual(row["comment"], "Noise levels")
                        saved = Path(main.download(item["pair_id"], "header").path)
                        self.assertEqual(json.loads(saved.read_bytes()), row["header"])
            conn.rollback()
