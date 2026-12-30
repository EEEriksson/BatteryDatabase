import asyncio
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from app import database, main


def get_spectra(ids, disconnected=lambda: False):
    """Exercise FastAPI query validation and disconnect handling without a running server."""
    messages = []

    async def receive():
        return {"type": "http.disconnect" if disconnected() else "http.request"}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "method": "GET", "scheme": "http", "path": "/spectra", "headers": [],
        "query_string": urlencode([("pair_id", key) for key in ids]).encode(),
    }
    asyncio.run(main.app(scope, receive, send))
    return messages[0]["status"], dict(messages[0]["headers"]), json.loads(messages[-1]["body"])


class SpectrumBatchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, SPECTRUM_CACHE_DIR=str(root / "cache")))
        self.enterContext(patch.object(main, "UPLOAD_DIR", root))
        self.path = root / "legacy.MAT"
        self.path.write_bytes(b"sample")
        self.record = dict(data_filename=None, data_path=str(self.path), record_kind="measurement")
        self.ids = [str(uuid4()) for _ in range(8)]
        self.find = self.enterContext(patch.object(main, "find_spectrum_files"))
        self.find.return_value = dict.fromkeys(self.ids, self.record)
        self.read = self.enterContext(patch.object(main, "read_impedance"))
        self.sample = {"real": [1.0], "imag": [-2.0], "frequency_hz": None}
        self.read.return_value = self.sample

    def test_batch_and_single_route_share_the_rebuilt_cache(self):
        key = self.ids[0]
        self.assertEqual(get_spectra([key])[2]["spectra"][0]["data"], self.sample)
        self.assertEqual(main.impedance(key), self.sample)
        self.assertEqual(get_spectra([key])[2]["spectra"][0]["data"], self.sample)
        self.read.assert_called_once()
        self.path.write_bytes(b"updated")
        self.assertEqual(main.impedance(key), self.sample)
        self.assertEqual(self.read.call_count, 2)
        self.path.unlink()
        with self.assertRaises(main.HTTPException) as error:
            main.impedance(key)
        self.assertEqual(error.exception.status_code, 404)

    def test_batch_size_and_uuid_validation_precede_lookup(self):
        for invalid in ([], ["invalid"], self.ids + [str(uuid4())]):
            with self.subTest(ids=invalid):
                self.assertEqual(get_spectra(invalid)[0], 422)
        self.find.assert_not_called()
        self.assertEqual(get_spectra(self.ids)[0], 200)
        self.find.assert_called_once_with(self.ids)
        self.assertEqual(self.read.call_count, 8)

    def test_one_lookup_keeps_order_and_isolates_bad_files(self):
        ids = self.ids
        self.find.return_value = {
            ids[6]: self.record,
            ids[5]: dict(self.record, data_filename="upload.mat"),
            ids[4]: dict(self.record, data_path=__file__),
            ids[3]: dict(self.record, data_filename="notes.csv"),
            ids[2]: dict(self.record, record_kind="run_end"),
            ids[0]: self.record,
        }
        ids[-1] = ids[0]  # Repeated IDs retain their positions with a single parse.
        self.read.side_effect = [self.sample, ValueError("Invalid spectrum"), self.sample]
        status, _, body = get_spectra(ids)
        self.assertEqual(status, 200)
        self.find.assert_called_once_with(ids)
        self.assertEqual(self.read.call_count, 3)
        self.assertEqual([row["pair_id"] for row in body["spectra"]], ids)
        for i, row in enumerate(body["spectra"]):
            if i in (0, 6, 7):
                self.assertEqual(row, {"pair_id": ids[i], "data": self.sample})
            else:
                self.assertEqual(set(row), {"pair_id", "error"})
                self.assertNotIn(str(self.path), row["error"])
        self.assertEqual(body["spectra"][5]["error"], "Invalid spectrum")

    def test_overload_rejects_both_routes_before_database_access(self):
        with main.spectrum_job(), main.spectrum_job():
            status, headers, _ = get_spectra(self.ids)
            self.assertEqual(status, 429)
            self.assertIn(b"retry-after", headers)
            with self.assertRaises(main.HTTPException) as error:
                main.impedance(self.ids[0])
            self.assertEqual(error.exception.status_code, 429)
            self.find.assert_not_called()
        self.assertEqual(get_spectra(self.ids[:1])[0], 200)

    def test_worker_outage_stops_remaining_reads_and_releases_slot(self):
        self.read.side_effect = main.MatWorkerError()
        with main.spectrum_job():
            self.assertEqual(get_spectra(self.ids)[0], 503)
            self.read.assert_called_once()
            self.read.side_effect = None
            self.assertEqual(get_spectra(self.ids[:1])[0], 200)

    def test_client_disconnect_stops_after_current_file(self):
        status, _, _ = get_spectra(self.ids, disconnected=lambda: self.read.called)
        self.assertEqual(status, 499)
        self.read.assert_called_once()


@unittest.skipUnless(os.getenv("TEST_POSTGRES") == "1", "requires PostgreSQL")
class SpectrumLookupTests(unittest.TestCase):
    def test_lookup_includes_legacy_rows_and_excludes_other_files(self):
        ids = [str(uuid4()) for _ in range(3)]
        conn = self.enterContext(closing(database.get_db_connection()))
        with conn.cursor() as cur:
            cur.execute("SET LOCAL search_path = pg_temp")
            cur.execute("CREATE TEMP TABLE file_pairs(pair_id uuid PRIMARY KEY, data_path text, is_run_end bool)")
            cur.execute("CREATE TEMP TABLE test_headers(pair_id uuid PRIMARY KEY, data_filename text)")
            cur.execute("""INSERT INTO file_pairs VALUES (%s, 'legacy.mat', false),
                         (%s, 'data.bin', true), (%s, 'other.mat', false)""", ids)
            cur.execute("INSERT INTO test_headers VALUES (%s, 'end.mat')", [ids[1]])
        with patch.object(database, "get_db_connection", return_value=conn):
            files = database.find_spectrum_files(ids[:2])
        self.assertTrue(conn.closed)
        self.assertEqual(set(files), set(ids[:2]))
        self.assertIsNone(files[ids[0]]["data_filename"])
        self.assertEqual(files[ids[0]]["record_kind"], "measurement")
        self.assertEqual(files[ids[1]]["record_kind"], "run_end")
        self.assertEqual(files[ids[1]]["data_filename"], "end.mat")
