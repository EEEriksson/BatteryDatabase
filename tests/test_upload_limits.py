import asyncio
import json
import unittest
from io import BytesIO
from unittest.mock import patch

from fastapi import HTTPException, UploadFile

from app import main, upload_limits


def part(field, data, name=None):
    header = f'--test\r\nContent-Disposition: form-data; name="{field}"'
    if name:
        header += f'; filename="{name}"'
    return header.encode() + b"\r\n\r\n" + data + b"\r\n"


def post(path, chunks):
    """Exercise the real ASGI form binding, including requests without Content-Length."""
    messages = []
    stream = iter(chunks)

    async def receive():
        chunk = next(stream, b"")
        return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "method": "POST", "scheme": "http", "path": path,
        "query_string": b"", "headers": [(b"content-type", b"multipart/form-data; boundary=test")],
    }
    asyncio.run(main.app(scope, receive, send))
    return messages[0]["status"], json.loads(messages[-1]["body"])


class UploadLimitsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(upload_limits, "MAX_DATA_BYTES", 10))
        self.enterContext(patch.object(upload_limits, "MAX_METADATA_BYTES", 5))

    def test_limit_applies_during_receive_even_without_content_length(self):
        def too_large(field, limit):
            payload = part(field, b"x" * (limit + 1), "sample")
            yield payload[:-3]
            yield payload[-3:] + b"--test\r\n"
            self.fail("An oversized upload must be stopped before reading the next part")

        with patch.object(main, "parse_mat_with_spectrum") as reader, patch.object(main, "store_file_pair") as store:
            for path, field, limit in [
                ("/upload-mat", "data_file", 10), ("/upload-pair", "data_file", 10),
                ("/upload-pair", "metadata_file", 5),
            ]:
                with self.subTest(path=path, field=field):
                    code, response = post(path, too_large(field, limit))
                    self.assertEqual(code, 413)
                    self.assertIn(field, response["detail"])
            reader.assert_not_called()
            store.assert_not_called()

    def test_exact_limit_for_both_files(self):
        body = (part("metadata_file", b"12345", "meta.json")
                + part("data_file", b"0123456789", "scan.mat") + b"--test--\r\n")

        def check(metadata, data):
            self.assertEqual(metadata.file.read(), b"12345")
            self.assertEqual(data.file.read(), b"0123456789")
            return {"status": "success"}

        with patch.object(main, "store_file_pair", side_effect=check):
            self.assertEqual(post("/upload-pair", [body])[0], 200)

    def test_many_small_files_share_the_spool_without_mixing_data(self):
        files = [str(n).encode() for n in range(1005)]
        files[3:5] = [b"", b"0123456789"]
        body = b"".join(part("data_file", data, f"{i}.mat") for i, data in enumerate(files))
        body += part("location", b"Lab") + b"--test--\r\n"
        received = []

        def save(upload, defaults):
            self.assertEqual(defaults["location"], "Lab")
            stream = upload.file
            self.assertEqual(stream.tell(), 0)
            self.assertEqual(stream.seek(0, 2), len(files[len(received)]))
            stream.seek(0)
            received.append(stream.read(1) + stream.read(1024))
            self.assertEqual(stream.read(), b"")
            return {"status": "success"}

        with patch.object(main, "upload_mat", side_effect=save):
            code, response = post("/upload-mat", (body[n:n+823] for n in range(0, len(body), 823)))
        self.assertEqual(code, 200)
        self.assertEqual(received, files)
        self.assertEqual(response["results"][-1]["filename"], "1004.mat")

    def test_incomplete_upload_is_not_saved(self):
        with patch.object(main, "upload_mat") as upload:
            self.assertEqual(post("/upload-mat", [part("data_file", b"123", "test.mat")])[0], 400)
            upload.assert_not_called()

    def test_generated_header_and_direct_callers_are_bounded(self):
        with patch.object(main, "get_or_create_instrument") as db:
            for meta, data in [(b"123456", b"1"), (b"{}", b"x" * 11)]:
                with self.assertRaises(HTTPException) as error:
                    main.store_file_pair(UploadFile(BytesIO(meta)), UploadFile(BytesIO(data)))
                self.assertEqual(error.exception.status_code, 413)
            with patch.object(main, "parse_mat_with_spectrum", return_value=({"larger": "header"}, False, None)):
                with self.assertRaises(HTTPException) as error:
                    main.upload_mat(UploadFile(BytesIO(b"x"), filename="sample.mat"))
                self.assertEqual(error.exception.status_code, 413)
            db.assert_not_called()
