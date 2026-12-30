import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile

from app import main
from app.search import SearchError, search_condition


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "uploads"
        self.enterContext(patch.object(main, "UPLOAD_DIR", self.root))
        self.header = dict(user_id=str(uuid4()), username="alice",
                           instrument_name="EIS", timestamp="2026-01-02T03:04:05Z",
                           extra={"unit": "V"})
        self.pair_id = uuid4()

    def upload(self):
        return main.upload_file_pair(
            UploadFile(BytesIO(json.dumps(self.header).encode()), filename="header.json"),
            UploadFile(BytesIO(b"\x00\xff"), filename="sample.mat"),
        )

    @patch.object(main, "get_or_create_instrument", return_value="instrument")
    @patch.object(main, "save_pair_to_db")
    def test_round_trip(self, save, instrument):
        save.return_value = self.pair_id
        self.assertEqual(self.upload()["pair_id"], self.pair_id)
        args, kwargs = save.call_args
        self.assertEqual(json.loads(kwargs["header_json"]), self.header)
        row = dict(metadata_path=args[3], data_path=args[4], header=None,
                   header_filename=None, data_filename=kwargs["data_filename"])
        with patch.object(main, "find_test", side_effect=lambda _: row.copy()):
            detail = main.test_detail(self.pair_id)
            self.assertEqual(detail["header"], self.header)
            self.assertNotIn("metadata_path", detail)
            response = main.download(self.pair_id, "data")
            self.assertEqual(response.filename, "sample.mat")
            self.assertEqual(Path(response.path).read_bytes(), b"\x00\xff")
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(Path(args[4]).read_bytes(), b"\x00\xff")

    @patch.object(main, "get_or_create_instrument", return_value="instrument")
    @patch.object(main, "save_pair_to_db", side_effect=RuntimeError)
    def test_failed_insert_cleans_up_both_files(self, save, instrument):
        with self.assertRaises(RuntimeError):
            self.upload()
        self.assertFalse(any(f.is_file() for f in self.root.rglob("*")))

    def test_blocks_outside_files(self):
        for path in [Path(__file__), self.root / "missing"]:
            with self.assertRaises(HTTPException) as error:
                main.stored_file(path)
            self.assertEqual(error.exception.status_code, 404)

    @patch.object(main, "read_impedance")
    @patch.object(main, "find_spectrum_files")
    def test_spectrum_checks_file_and_fails_independently_of_details(self, find, read):
        self.root.mkdir()
        stored = self.root / "sample.bin"
        stored.write_bytes(b"sample")
        row = dict(data_filename="sample.MAT", data_path=str(stored), record_kind="measurement")
        for record, status in (
            (None, 404), (dict(row, record_kind="run_end"), 422),
            (dict(row, data_filename="notes.csv"), 422), (dict(row, data_path=__file__), 404),
        ):
            find.return_value = {str(self.pair_id): record} if record else {}
            with self.assertRaises(HTTPException) as error:
                main.impedance(self.pair_id)
            self.assertEqual(error.exception.status_code, status)
        read.assert_not_called()
        find.return_value = {str(self.pair_id): row}
        for failure, status in ((ValueError("No spectrum"), 422), (main.MatWorkerError(), 503)):
            read.side_effect = failure
            with self.assertRaises(HTTPException) as error:
                main.impedance(self.pair_id)
            self.assertEqual(error.exception.status_code, status)

    @patch.object(main, "search_tests", return_value=[{"id": 1}, {"id": 2}])
    def test_page(self, search):
        page = main.list_tests("cell", limit=1, offset=4)
        search.assert_called_once_with("cell", None, None, 2, 4, battery_id=None, provider_id=None,
                                       run_id=None, kind=None, saturated=None, start_voltage_gt=None,
                                       start_voltage_lt=None, end_voltage_gt=None, end_voltage_lt=None,
                                       start_voltage_gte=None, start_voltage_lte=None,
                                       end_voltage_gte=None, end_voltage_lte=None,
                                       comparison_only=False, after_id=None)
        self.assertEqual(page, {"tests": [{"id": 1}], "has_more": True})

    @patch.object(main, "search_tests", return_value=[])
    def test_comparison_cursor(self, search):
        cursor = uuid4()
        for invalid in ({"after_id": cursor}, {"comparison_only": True, "after_id": cursor, "offset": 1}):
            with self.assertRaises(HTTPException) as error:
                main.list_tests(**invalid)
            self.assertEqual(error.exception.status_code, 422)
        search.assert_not_called()
        main.list_tests(comparison_only=True, after_id=cursor, limit=100)
        self.assertTrue(search.call_args.kwargs["comparison_only"])
        self.assertEqual(search.call_args.kwargs["after_id"], cursor)
        self.assertEqual(search.call_args.args[-2:], (101, 0))

    @patch.object(main, "search_tests", return_value=[])
    def test_voltage_filters(self, search):
        for bounds in (
            dict(start_voltage_gt=0, start_voltage_lt=4.2, end_voltage_gt=-1, end_voltage_lt=3),
            dict(start_voltage_gte=3.5, start_voltage_lte=3.6, end_voltage_gte=0, end_voltage_lte=0),
        ):
            main.list_tests("cell", **bounds)
            for key, value in bounds.items():
                self.assertEqual(search.call_args.kwargs[key], value)
        search.reset_mock()
        for invalid in ({"start_voltage_gt": 3, "start_voltage_lt": 3},
                        {"end_voltage_gt": 4.1, "end_voltage_lt": 3.5},
                        {"start_voltage_gte": 3.6, "start_voltage_lte": 3.5},
                        {"end_voltage_gte": 0, "end_voltage_lt": 0},
                        {"start_voltage_gt": 3, "start_voltage_lte": 3},
                        {"start_voltage_gt": 0, "start_voltage_gte": 1},
                        {"end_voltage_lt": 1, "end_voltage_lte": 0},
                        {"start_voltage_lte": float("inf")}, {"end_voltage_gte": float("nan")},
                        {"start_voltage_lt": float("nan")}, {"end_voltage_gt": float("inf")}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(HTTPException) as error:
                    main.list_tests(**invalid)
                self.assertEqual(error.exception.status_code, 422)
        search.assert_not_called()

    def test_routes(self):
        paths = main.app.openapi()["paths"]
        self.assertIn("/tests/{pair_id}/files/{kind}", paths)
        self.assertIn("/tests/by-user/{username}", paths)
        self.assertIn("/providers", paths)
        self.assertIn("/batteries/{battery_id}", paths)
        self.assertTrue(Path(main.catalog().path).exists())

    @patch.object(main, "get_or_create_cell", return_value="cell")
    @patch.object(main, "get_or_create_instrument", return_value="instrument")
    @patch.object(main, "save_pair_to_db")
    def test_equipment(self, save, instrument, cell):
        self.header = {
            "schema_version": "1.0",
            "instrument": {"model": "EIS-100", "serial_number": "0001",
                           "tester_id": "LAB1_EIS-0001", "last_calibration_date": "2026-06-01"},
            "device": {"device_id": "CELL-0001", "attributes": {
                "Nominal Capacity": {"value": 3.0, "unit": "Ah"},
                "Lot / Batch Number": {"value": "B-2026-114"},
            }},
        }
        self.upload()
        instrument.assert_called_once_with("EIS-100")
        cell.assert_called_once_with("CELL-0001")
        args, kwargs = save.call_args
        self.assertIsNone(args[0])
        self.assertEqual(args[2], "CELL-0001")
        self.assertIsNone(kwargs["measured_at"])
        self.assertEqual(json.loads(kwargs["header_json"]), self.header)
        self.header["test"] = {"test_name": "A/B", "start_time": "2026-11-08T09:15:30Z"}
        self.upload()
        args, kwargs = save.call_args
        self.assertEqual(args[2], "A/B")
        self.assertEqual(kwargs["measured_at"].hour, 9)
        header, data = Path(args[3]), Path(args[4])
        token = header.name.split("_")[0]
        self.assertEqual(header.parent, self.root / "pairs" / token[:2] / token[2:3])
        self.assertEqual(header.parent, data.parent)

    @patch.object(main, "get_or_create_cell", return_value="cell")
    @patch.object(main, "get_or_create_instrument", return_value="instrument")
    @patch.object(main, "save_pair_to_db")
    def test_filename_and_parameters(self, save, instrument, cell):
        self.header = {
            "instrument": {"model": "Clarity"}, "device": {"device_id": "C1"},
            "test": {"file_name": "scan.csv", "operator": "Test Operator",
                     "signal_parameters": {"spacing": {"type": "lin", "lin_separation": 10}}},
        }
        self.upload()
        self.assertEqual(save.call_args.args[2], "scan.csv")
        self.assertIsNone(save.call_args.args[0])
        self.assertEqual(json.loads(save.call_args.kwargs["header_json"]), self.header)

    def test_invalid_test_details(self):
        for test in ({"channel_number": True}, {"location": 3},
                     {"test_conditions": {"saturated": "sometimes"}},
                     {"test_conditions": {"start_voltage": {"unit": "V"}}},
                     {"signal_parameters": {"spacing": {"type": "log", "log_separation": 5}}}):
            with self.subTest(test=test), self.assertRaises(HTTPException) as error:
                self.header = {"instrument": {"model": "Clarity"},
                               "device": {"device_id": "C1"}, "test": test}
                self.upload()
            self.assertEqual(error.exception.status_code, 400)
            self.assertFalse(self.root.exists())

    def test_bad_attribute(self):
        self.header = {"instrument": {"model": "EIS-100"},
                       "device": {"device_id": "C1", "attributes": {"Mass": {"unit": "g"}}}}
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 400)
        self.assertFalse(self.root.exists())

    def test_device_validation(self):
        for data in ({"family": {"production_date": "2026-02-31"}},
                     {"family": {"attributes": {"Mass": {"unit": "g"}}}},
                     {"age": {"cycles": -1}}, {"age": {"cycles": True}},
                     {"project": {"customer": 42}}, {"internal_serial": 7}):
            with self.subTest(data=data), self.assertRaises(HTTPException) as error:
                main.validate_device(data)
            self.assertEqual(error.exception.status_code, 400)

    def test_search_syntax(self):
        fields = {"any": "test_name", "operator": "operator_name"}
        sql, params = search_condition('operator:"Lee OR Kim" and ("A (1)" or "B ""2""")', fields)
        self.assertEqual(params, ["Lee OR Kim", "A (1)", 'B "2"'])
        self.assertNotIn("Lee", sql)
        self.assertEqual(sql.count("%s"), 3)
        for query in ("AND A", "A OR", "A OR OR B", "A (B)", "A AND (B", "(A) B",
                      "()", "operator:", '""', '"unfinished', "unknown:x",
                      " OR ".join(["value"] * 25), "(" * 13 + "x" + ")" * 13):
            with self.subTest(query=query), self.assertRaises(SearchError):
                search_condition(query, fields)
