import json
import os
import subprocess
import unittest
from io import BytesIO
from unittest.mock import patch

from scipy.io import savemat

from app import mat_worker


NAME = "CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat"


class MatWorkerTests(unittest.TestCase):
    def setUp(self):
        self.file = BytesIO()
        savemat(self.file, {"U_oc": 3.42}, do_compression=True)
        self.enterContext(patch.dict(os.environ, DB_PASS="never-forward"))
        os.environ.pop("MAT_WORKER_URL", None)

    def test_standalone_import_uses_a_clean_process_and_preserves_input(self):
        original = self.file.getvalue()
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            header, end = mat_worker.parse_mat(NAME, self.file, {"location": "Malmö"})
        self.assertNotIn("DB_PASS", run.call_args.kwargs["env"])
        self.assertGreater(run.call_args.kwargs["timeout"], 0)
        self.assertTrue(end)
        self.assertEqual(header["test"]["location"], "Malmö")
        self.assertEqual(self.file.read(), original)

    def test_configured_service_never_falls_back_to_api(self):
        os.environ["MAT_WORKER_URL"] = "http://mat-worker:8010"
        with patch.object(mat_worker, "_local") as local:
            for failure in (TimeoutError(), ConnectionError()):
                with patch.object(mat_worker, "_remote", side_effect=failure):
                    with self.assertRaises(mat_worker.MatWorkerError):
                        mat_worker.parse_mat(NAME, self.file)
                    self.assertEqual(self.file.tell(), 0)
            local.assert_not_called()

    def test_worker_protocol_streams_one_file_and_preserves_metadata(self):
        os.environ["MAT_WORKER_URL"] = "http://mat-worker:8010"
        original = self.file.getvalue()
        with patch("http.client.HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200

            def receive(method, path, body, headers):
                self.assertEqual((method, path), ("POST", "/parse"))
                request = b"".join(body)
                self.assertEqual(int(headers["Content-Length"]), len(request))
                self.assertEqual(request.split(b"\n", 1)[1], original)
                response.read.return_value = mat_worker._parse(BytesIO(request), len(request))

            connection.return_value.request.side_effect = receive
            header, end = mat_worker.parse_mat(NAME, self.file, {"comment": "first\nsecond"})
        self.assertTrue(end)
        self.assertEqual(header["test"]["comment"], "first\nsecond")
        self.assertEqual(self.file.read(), original)
        connection.return_value.close.assert_called_once()
        response.read.assert_called_once_with(mat_worker.MAX_METADATA_BYTES + 1)

    @patch.object(mat_worker, "MAX_METADATA_BYTES", 512)
    def test_response_must_be_bounded_json_with_a_header_and_boolean(self):
        os.environ["MAT_WORKER_URL"] = "http://mat-worker:8010"
        for reply in (b"not JSON", b"[]", b'{"header":{},"is_run_end":1}',
                      b" " * mat_worker.MAX_METADATA_BYTES + b"{}"):
            with patch.object(mat_worker, "_remote", return_value=reply):
                with self.assertRaises(mat_worker.MatWorkerError):
                    mat_worker.parse_mat(NAME, self.file)

    def test_data_limit_applies_before_subprocess_and_again_in_worker(self):
        with patch.object(mat_worker, "MAX_DATA_BYTES", 8), patch.object(mat_worker, "_local") as local:
            with self.assertRaisesRegex(ValueError, "too large"):
                mat_worker.parse_mat(NAME, self.file)
            local.assert_not_called()
            self.assertEqual(self.file.tell(), 0)
            request = json.dumps([NAME, None]).encode() + b"\n" + self.file.read()
            result = mat_worker._parse(BytesIO(request), len(request))
            self.assertIn("error", json.loads(result))

    def test_oversized_generated_header_rejected_in_worker(self):
        with patch.object(mat_worker, "MAX_METADATA_BYTES", 250):
            with self.assertRaisesRegex(ValueError, "header is too large"):
                mat_worker.parse_mat(NAME, self.file)
