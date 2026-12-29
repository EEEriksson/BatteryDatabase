import json
import unittest
from io import BytesIO

from fastapi import HTTPException, UploadFile
from scipy.io import savemat

from app.main import upload_mat
from app.mat_header import mat_export, mat_header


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
        self.assertEqual(header["device"]["device_label"], "Sam33G3-2")
        self.assertEqual(header["device"]["internal_serial"], "2")
        family = header["device"]["family"]
        self.assertEqual(family["family"], "33G3")
        self.assertEqual(family["value"], "33G3")
        self.assertEqual(family["batch"], "GJ3T")
        self.assertEqual(family["attributes"]["Nominal Capacity"], {"value": 3.3, "unit": "Ah"})
        test = header["test"]
        self.assertEqual(test["start_time"], "2026-09-12T17:40:48+02:00")
        self.assertNotIn("procedure_name", test)
        self.assertEqual(test["test_type"], "Discharge EIS")
        params = test["signal_parameters"]
        self.assertEqual(params["test_current_avg"], {"value": 0.99, "unit": "A"})
        self.assertNotIn("peak_current_multiplier", params)
        self.assertNotIn("test_current_peak", params)
        self.assertIn("-I2-", test["file_name"])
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
            self.assertEqual(header["device"]["device_label"], "Other-Batch-007")
            self.assertEqual(header["device"]["internal_serial"], "007")
            self.assertNotIn("manufacturer", header["device"]["family"])
            test = header["test"]
            self.assertEqual(test["test_type"], test_type)
            self.assertEqual(test["start_time"], "2026-01-03T10:20:30+01:00")
            if suffix == "C":
                self.assertEqual(test["procedure_name"], "In Operando Scan")
            else:
                self.assertEqual(test["signal_parameters"]["spacing"], {"type": "lin", "lin_separation": 8})
                self.assertNotIn("procedure_name", test)

    def test_sense_gain_and_saturation(self):
        name = "CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat"
        for sat in (0, 1):
            stream = export(EIS_n={"sat": sat, "I_avg": 0.0013}, U_oc=3.37, I_gain=0.0005,
                            infoStr="TestTime: 120")
            header = mat_header(name, stream, {"manufacturer": "Lab", "device_project": "B"})
            device = header["device"]
            self.assertEqual(device["family"]["family"], "NMC622")
            self.assertEqual(device["family"]["manufacturer"], "Lab")
            self.assertEqual(device["internal_serial"], "LD17")
            self.assertEqual(device["project"]["name"], "B")
            test = header["test"]
            self.assertEqual(test["procedure_name"], "In Operando Scan")
            self.assertIs(test["test_conditions"]["saturated"], bool(sat))
            self.assertEqual(test["signal_parameters"]["test_current_peak"], {"value": 0.0026273, "unit": "A"})
            self.assertEqual(test["signal_parameters"]["duration"], {"value": 120, "unit": "s"})
            self.assertNotIn("peak_current_multiplier", test["signal_parameters"])

    def test_final_state_only(self):
        name = "SB3a_MCC_Sam33GJ3T-1-I3-Lix2_2026-09-13_19.23.26.mat"
        header, is_run_end = mat_export(name, export(U_oc=2.84, myDeviceID="MCC18"), {"manufacturer": "Unknown"})
        self.assertTrue(is_run_end)
        self.assertEqual(header["device"]["family"]["manufacturer"], "Samsung SDI")
        test = header["test"]
        self.assertNotIn("record_kind", test)
        self.assertEqual(test["test_conditions"]["end_voltage"], {"value": 2.84, "unit": "V"})
        self.assertNotIn("test_type", test)
        self.assertNotIn("signal_parameters", test)

    def test_explicit_peak_without_gain(self):
        name = "SB3a_MCC_Sam33GJ3T-2-I0.2c-Lix2_2026-09-12_17.40.48.mat"
        stream = export(EIS_n={"I_peak": 0.19, "sat": "false"}, sat=1)
        header, is_run_end = mat_export(name, stream)
        self.assertFalse(is_run_end)
        test = header["test"]
        self.assertIs(test["test_conditions"]["saturated"], False)
        self.assertEqual(test["signal_parameters"]["test_current_peak"], {"value": 0.19, "unit": "A"})

    def test_device_defaults_and_precedence(self):
        name = "CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat"
        defaults = {
            "manufacturer": "Shared", "production_date": "2026-01-02", "device_project": "B",
            "customer": "Lab", "age_description": "New from box", "cycles": 0,
        }
        source = {
            "family": {"manufacturer": "From file", "production_date": "2025-03-04"},
            "project": {"name": "From file"}, "age": {"description": "Cycle aged", "cycles": 5.0},
        }
        stream = export(n_sep=10, device=source)
        device = mat_header(name, stream, defaults)["device"]
        self.assertEqual(device["family"]["manufacturer"], "From file")
        self.assertEqual(device["family"]["production_date"], "2025-03-04")
        self.assertEqual(device["project"], {"name": "From file", "customer": "Lab"})
        self.assertEqual(device["age"], {"description": "Cycle aged", "cycles": 5, "unit": "cycles"})
        device = mat_header(name, export(n_sep=10), defaults)["device"]
        self.assertEqual(device["family"]["production_date"], "2026-01-02")
        self.assertEqual(device["age"], {"description": "New from box", "cycles": 0, "unit": "cycles"})
        device = mat_header(name, export(n_sep=10))["device"]
        self.assertEqual(device["device_label"], "NMC622-LD17")
        self.assertNotIn("manufacturer", device["family"])
        self.assertNotIn("age", device)
        self.assertNotIn("project", device)

    def test_invalid_export(self):
        name = "SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat"
        for filename, stream in [
            ("other.mat", export(n_sep=10)),
            (name, BytesIO(b"bad")),
            (name, export(unrelated=123)),
            (name, export(n_sep=float("nan"))),
            (name, export(U_oc=float("inf"))),
            (name, export(EIS_n={"sat": 3})),
            (name, export(n_sep=10, I_gain=float("nan"))),
            (name, export(n_sep=10, device={"age": {"cycles": -1}})),
            (name, export(n_sep=10, device={"age": {"cycles": 0.1}})),
            (name, export(n_sep=10, device={"project": {"name": [1, 2]}})),
        ]:
            with self.assertRaises(HTTPException) as error:
                upload_mat(UploadFile(stream, filename=filename))
            self.assertEqual(error.exception.status_code, 400)
