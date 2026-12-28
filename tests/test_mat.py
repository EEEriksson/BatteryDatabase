import json
import unittest
from io import BytesIO

from fastapi import HTTPException, UploadFile
from scipy.io import savemat

from app.main import upload_mat
from app.mat_header import mat_header


def export(**values):
    stream = BytesIO()
    savemat(stream, values, do_compression=True)
    stream.seek(0)
    return stream


class MatTests(unittest.TestCase):
    def test_prototype(self):
        stream = export(n_sep=10, nfPDec=200, EIS_n={"I_avg": 0.99})
        header = mat_header("SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat", stream)
        self.assertEqual(stream.tell(), 0)
        self.assertNotIn("MCC", json.dumps(header))
        self.assertEqual(header["instrument"]["model"], "Clarity")
        self.assertEqual(header["instrument"]["serial_number"], "0.3a")
        self.assertEqual(header["device"]["family"], "33G3")
        self.assertEqual(header["device"]["batch"], "GJ3T")
        self.assertEqual(header["device"]["serial_number"], "2")
        test = header["test"]
        self.assertEqual(test["start_time"], "2026-09-12T17:40:48+02:00")
        self.assertNotIn("procedure_name", test)
        self.assertEqual(test["test_type"], "Discharge EIS")
        params = test["signal_parameters"]
        self.assertEqual(params["test_current_avg"], {"value": 0.99, "unit": "A"})
        self.assertEqual(params["peak_current_multiplier"]["value"], 2)
        self.assertEqual(params["spacing"], {
            "type": "log", "lin_separation": 10,
            "log_separation": {"value": 200, "unit": "per_decade"},
        })

    def test_manual_defaults_and_file_precedence(self):
        defaults = {
            "location": "Lab 1", "operator": "User", "procedure_name": "Single Scan",
            "description": "First test", "project": "Project A", "comment": "   ",
        }
        name = "SB3a_MCC_Sam33GJ3T-2-I0.2c-Lix2io_2026-09-12_17.40.48.mat"
        stream = export(
            n_sep=10, test={"location": "Lab 2"}, EIS_n={"operator": "Instrument operator"},
            infoStr="Project: Project B", description="  ",
        )
        test = mat_header(name, stream, defaults)["test"]
        self.assertEqual(test["test_type"], "Charge EIS")
        self.assertEqual(test["location"], "Lab 2")
        self.assertEqual(test["operator"], "Instrument operator")
        self.assertEqual(test["project"], "Project B")
        self.assertEqual(test["description"], "First test")
        self.assertEqual(test["procedure_name"], "In Operando Scan")
        self.assertNotIn("comment", test)
        test = mat_header(name.replace("2io_", "2_"), export(n_sep=10), defaults)["test"]
        self.assertEqual(test["procedure_name"], "Single Scan")
        self.assertEqual(test["location"], "Lab 1")

    def test_sense_and_unknown_battery(self):
        for suffix, test_type, signal in [("C", "Charge EIS", "Lix2io"), ("D", "Discharge EIS", "Lix")]:
            name = f"CC12_X_Other-Batch-007-I2{suffix}-{signal}_2026-01-03_10.20.30.mat"
            header = mat_header(name, export(n_sep=8))
            self.assertEqual(header["instrument"]["model"], "Sense")
            self.assertEqual(header["instrument"]["serial_number"], "0.12")
            self.assertEqual(header["device"], {"device_id": "Other-Batch-007", "serial_number": "007"})
            test = header["test"]
            self.assertEqual(test["test_type"], test_type)
            self.assertEqual(test["start_time"], "2026-01-03T10:20:30+01:00")
            if suffix == "C":
                self.assertEqual(test["procedure_name"], "In Operando Scan")
            else:
                self.assertEqual(test["signal_parameters"]["spacing"], {"type": "lin", "lin_separation": 8})
                self.assertNotIn("procedure_name", test)

    def test_invalid_export(self):
        name = "SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat"
        for filename, stream in [
            ("other.mat", export(n_sep=10)),
            (name, BytesIO(b"bad")),
            (name, export(unrelated=123)),
            (name, export(n_sep=float("nan"))),
        ]:
            with self.assertRaises(HTTPException) as error:
                upload_mat(UploadFile(stream, filename=filename))
            self.assertEqual(error.exception.status_code, 400)
