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
    def setUp(self):
        # Keep schema creation and all writes in one uncommitted transaction.
        conn = self.enterContext(closing(database.get_db_connection()))
        self.addCleanup(conn.rollback)
        self.cur = self.enterContext(conn.cursor())
        schema = "upload_test_" + uuid4().hex
        self.cur.execute(f"CREATE SCHEMA {schema}")
        self.cur.execute(f"SET LOCAL search_path TO {schema}")
        self.cur.execute(Path("db/init.sql").read_text())
        self.migrations = sorted(main.MIGRATIONS.glob("*.sql"))
        for path in self.migrations:
            self.cur.execute(path.read_text())
        session = MagicMock()
        session.cursor = conn.cursor
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(main, "UPLOAD_DIR", Path(tmp)))
        self.enterContext(patch.object(database, "get_db_connection", return_value=session))

    def test_example(self):
        header = Path("data/example_instrument_upload.json").read_bytes()
        cur = self.cur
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
        self.assertEqual(row["device_label"], "Sam33G3-1")
        self.assertEqual(row["family"], "33G3")
        self.assertEqual(row["age_cycles"], 0)
        self.assertEqual(row["device_project"], "B")
        self.assertEqual(row["customer"], "Battery Research Lab")
        self.assertEqual(row["production_date"], "2026-01-01")
        self.assertEqual(row["chemistry"], "NMC")
        self.assertEqual(row["capacity"], {"value": 3.3, "unit": "Ah"})
        self.assertEqual(main.battery_detail(row["battery_id"])["provider_id"], row["provider_id"])
        self.assertEqual(main.provider_detail(row["provider_id"])["battery_count"], 1)
        self.assertEqual(row["measured_at"].timestamp(), 1794129330)
        self.assertEqual(len(database.search_tests("Lars Eriksson", None, None, 25, 0)), 1)
        cur.execute("DELETE FROM test_details")
        for _ in range(2):
            for path in self.migrations:
                cur.execute(path.read_text())
        cur.execute("SELECT section, count(*) FROM test_parameters GROUP BY section")
        self.assertEqual(dict(cur.fetchall()), {"test_conditions": 5, "signal_parameters": 5})
        cur.execute("SELECT value, unit FROM test_parameters WHERE name='duration'")
        self.assertEqual(cur.fetchone(), (62.4, "s"))
        cur.execute("SELECT count(*) FROM test_device_attributes")
        self.assertEqual(cur.fetchone()[0], len(json.loads(header)["device"]["family"]["attributes"]))
        cur.execute("DELETE FROM file_pairs")
        cur.execute("SELECT count(*) FROM test_parameters")
        self.assertEqual(cur.fetchone()[0], 0)

    def test_sample_mat_files(self):
        sample = Path("data/SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat")
        if not sample.exists():
            self.skipTest('requires local MAT sample')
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

    def test_mixed_instrument_batch(self):
        samples = [
            Path("data/CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat"),
            Path("data/SB3a_MCC_Sam33GJ3T-1-I3-Lix2_2026-09-13_19.23.26.mat"),
            Path("data/SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat"),
        ]
        if not all(sample.exists() for sample in samples):
            self.skipTest("requires the local Clarity and Sense MAT samples")
        files = [UploadFile(self.enterContext(path.open("rb")), filename=path.name) for path in samples]
        results = main.upload_mat_files(files, device_project="B", customer="Lab", cycles=0)["results"]
        self.assertEqual([item["status"] for item in results], ["success"] * 3)
        sense, marker, clarity = [main.test_detail(item["pair_id"]) for item in results]
        example = json.loads(Path("data/example_instrument_upload.json").read_bytes())

        def check_keys(actual, template):
            self.assertLessEqual(actual.keys(), template.keys())
            for key, value in actual.items():
                if isinstance(value, dict):
                    check_keys(value, template[key])

        for path, row in zip(samples, (sense, marker, clarity)):
            check_keys(row["header"], example)
            self.assertEqual(Path(main.download(row["pair_id"], "data").path).read_bytes(), path.read_bytes())
            self.assertEqual(row["device_project"], "B")
            self.assertEqual(row["age_cycles"], 0)
        self.assertEqual(sense["provider_name"], "Uppsala")
        self.assertEqual(clarity["provider_name"], "Samsung SDI")
        # Source values are signed. Only the plot negates the imaginary axis.
        spectrum = main.impedance(sense["pair_id"])
        self.assertEqual(len(spectrum["real"]), 784)
        self.assertAlmostEqual(spectrum["frequency_hz"][0], 0.025)
        self.assertAlmostEqual(spectrum["real"][0], 57.6684898331)
        self.assertAlmostEqual(spectrum["imag"][0], -15.0347327808)
        other = main.impedance(clarity["pair_id"])
        self.assertEqual(len(other["imag"]), 645)
        self.assertLess(min(other["imag"]), 0)
        self.assertGreater(max(other["imag"]), 0)
        self.assertIsNone(sense["manufacturer"])
        self.assertNotIn("manufacturer", sense["header"]["device"]["family"])
        self.assertEqual(sense["internal_serial"], "LD17")
        for row, amps in ((sense, 0.0026273), (clarity, 2)):
            self.assertIs(row["saturated"], False)
            self.assertIsNone(row["run_id"])
            params = row["header"]["test"]["signal_parameters"]
            self.assertEqual(params["test_current_peak"], {"value": amps, "unit": "A"})
        self.assertEqual(marker["record_kind"], "run_end")
        self.assertNotIn("record_kind", marker["header"]["test"])
        self.assertEqual(marker["end_voltage"], {"value": 2.8405450765138993, "unit": "V"})
        self.assertIsNone(marker["saturated"])
        self.assertEqual(marker["provider_id"], clarity["provider_id"])
        self.assertNotEqual(marker["battery_id"], clarity["battery_id"])
        self.assertEqual(main.list_tests_by_instrument("Clarity")["count"], 1)
        self.assertEqual(len(main.list_tests("customer:Lab AND cycles:0", saturated=False)["tests"]), 2)
        self.assertEqual(len(main.batteries("family:33G3 OR family:NMC622")["batteries"]), 3)
        self.assertEqual(len(main.providers("Samsung OR Uppsala")["providers"]), 2)
        self.assertEqual(main.list_tests("provider:Uppsala")["tests"][0]["pair_id"], sense["pair_id"])
        self.assertEqual(main.batteries("provider:Uppsala")["batteries"][0]["battery_id"], sense["battery_id"])
        self.assertEqual(main.providers("provider:Uppsala")["providers"][0]["battery_count"], 1)

    def save_header(self, device, test, tester="SB3a", *, is_run_end=False):
        header = {"instrument": {"model": "Clarity", "tester_id": tester},
                  "device": device, "test": test}
        return main.store_file_pair(
            UploadFile(BytesIO(json.dumps(header).encode()), filename="header.json"),
            UploadFile(BytesIO(b"sample"), filename="sample.mat"),
            is_run_end=is_run_end,
        )["pair_id"]

    def test_provider_and_battery_identity(self):
        legacy = {"device_id": "Sam33GJ3T-2", "serial_number": "2", "family": "33G3",
                  "manufacturer": "Samsung SDI", "batch": "GJ3T"}
        # Simulate the upgrade with a pre-existing, unlinked header.
        self.cur.execute("DROP TRIGGER link_battery ON test_details")
        old_id = self.save_header(legacy, {})
        self.cur.execute((main.MIGRATIONS / "005_batteries.sql").read_text())
        old = main.test_detail(old_id)
        self.assertEqual(old["header"]["device"], legacy)
        family = {"value": "33G3", "batch": "GJ3T", "manufacturer": "samsung sdi"}
        device = {"device_label": "Sam33G3-2", "internal_serial": "2", "family": family}
        new = main.test_detail(self.save_header(device, {}))
        self.assertEqual(old["battery_id"], new["battery_id"])
        self.assertEqual(new["family"], "33G3")
        self.assertEqual(main.battery_detail(old["battery_id"])["measurement_count"], 2)
        family["batch"] = "different"
        other = main.test_detail(self.save_header(device, {}))
        self.assertNotEqual(other["battery_id"], old["battery_id"])
        self.assertEqual(main.provider_detail(old["provider_id"])["battery_count"], 2)
        family["manufacturer"] = "Other company"
        separate = main.test_detail(self.save_header(device, {}))
        self.assertNotEqual(separate["battery_id"], other["battery_id"])
        self.assertEqual(len(main.providers()["providers"]), 2)
        self.assertEqual(len(main.batteries(provider_id=old["provider_id"])["batteries"]), 2)

    def test_supplier_is_independent_of_manufacturer(self):
        device = {"device_label": "NMC622-LD17", "family": {"value": "NMC622"}}
        first = main.test_detail(self.save_header(device, {}))
        self.assertEqual(first["provider_name"], "Uppsala")
        self.assertIsNone(first["manufacturer"])
        device["family"]["manufacturer"] = "Example Cells"
        second = main.test_detail(self.save_header(device, {}))
        self.assertEqual(second["battery_id"], first["battery_id"])
        self.assertEqual(second["provider_id"], first["provider_id"])
        self.assertEqual(second["manufacturer"], "Example Cells")
        self.assertEqual(second["header"]["device"], device)
        self.assertEqual(main.battery_detail(first["battery_id"])["manufacturer"], "Example Cells")
        self.assertEqual(main.list_tests("manufacturer:Uppsala")["tests"], [])
        self.assertEqual(main.batteries("manufacturer:Uppsala")["batteries"], [])
        query = 'provider:Uppsala AND manufacturer:"Example Cells"'
        self.assertEqual([r["pair_id"] for r in main.list_tests(query)["tests"]], [second["pair_id"]])
        self.assertEqual([r["battery_id"] for r in main.batteries(query)["batteries"]], [first["battery_id"]])

        # A family or serial fragment alone does not establish a provider.
        other = self.save_header({"device_label": "NMC622-LD170", "family": {"value": "NMC622"}}, {})
        self.assertIsNone(main.test_detail(other)["provider_id"])
        self.assertEqual(main.list_tests("provider:Unknown")["tests"][0]["pair_id"], other)
        self.assertEqual(main.batteries("provider:Unknown")["batteries"][0]["device_label"], "NMC622-LD170")
        self.assertEqual(main.providers("provider:Unknown")["providers"][0]["battery_count"], 1)

    def test_supplier_upgrade_preserves_existing_battery_and_files(self):
        self.cur.execute("DELETE FROM battery_provider_overrides")
        device = {"device_label": "NMC622-LD17", "family": {"value": "NMC622"}}
        pair = self.save_header(device, {"start_time": "2026-02-18T01:54:34+01:00"})
        old = main.test_detail(pair)
        self.assertIsNone(old["provider_id"])
        original = Path(main.download(pair, "header").path).read_bytes()
        for _ in range(2):
            for path in self.migrations:
                self.cur.execute(path.read_text())
        linked = main.test_detail(pair)
        self.assertEqual(linked["provider_name"], "Uppsala")
        self.assertEqual(linked["battery_id"], old["battery_id"])
        self.assertEqual(linked["header"], old["header"])
        self.assertEqual(Path(main.download(pair, "header").path).read_bytes(), original)
        end = self.save_header(device, {"start_time": "2026-02-18T02:00:00+01:00"}, is_run_end=True)
        self.assertEqual(main.test_detail(pair)["run_id"], end)
        provider = main.provider_detail(linked["provider_id"])
        self.assertEqual((provider["battery_count"], provider["measurement_count"], provider["run_end_count"]),
                         (1, 1, 1))

    def test_cc1_correction_preserves_battery_and_unrelated_suppliers(self):
        self.cur.execute("INSERT INTO battery_providers(name) VALUES ('Husqvarna') RETURNING provider_id")
        old_provider = self.cur.fetchone()[0]
        self.cur.execute("UPDATE battery_provider_overrides SET provider_id=%s WHERE device_label='NMC622-LD17'",
                         (old_provider,))
        pair = self.save_header({"device_label": "NMC622-LD17"}, {}, tester="CC1")
        other = self.save_header({"device_label": "Other", "manufacturer": "Husqvarna"}, {}, tester="CC1")
        before = main.test_detail(pair)
        self.assertEqual(before["provider_name"], "Husqvarna")
        for _ in range(2):
            self.cur.execute((main.MIGRATIONS / "006_battery_providers.sql").read_text())
        after = main.test_detail(pair)
        self.assertEqual(after["provider_name"], "Uppsala")
        self.assertEqual(after["header"], before["header"])
        self.assertEqual(after["battery_id"], before["battery_id"])
        self.assertEqual(main.test_detail(other)["provider_id"], old_provider)

    def test_supplier_upgrade_handles_an_existing_provider_record(self):
        self.cur.execute("DELETE FROM battery_provider_overrides")
        device = {"device_label": "NMC622-LD17", "family": {"value": "NMC622"}}
        unknown = self.save_header(device, {})
        device["family"]["manufacturer"] = "Uppsala"
        known = main.test_detail(self.save_header(device, {}))
        self.assertNotEqual(main.test_detail(unknown)["battery_id"], known["battery_id"])
        for _ in range(2):
            self.cur.execute((main.MIGRATIONS / "006_battery_providers.sql").read_text())
        self.assertEqual(main.test_detail(unknown)["battery_id"], known["battery_id"])
        self.assertIsNone(main.test_detail(unknown)["manufacturer"])
        self.assertEqual(main.battery_detail(known["battery_id"])["measurement_count"], 2)
        self.assertEqual(len(main.batteries()["batteries"]), 1)

    def test_markers_and_search(self):
        device = {"device_label": "NMC622-LD18", "family": {"value": "NMC622"}}

        def record(minute, *, end=False, channel=2, tester="CC1", saturated=False):
            test = {"start_time": f"2026-09-12T10:{minute:02}:00Z", "channel_number": channel,
                    "project": "Heat OR Cold", "operator": "Operator A"}
            if end:
                test.update(test_conditions={"end_voltage": {"value": 2.84, "unit": "V"}})
            else:
                test.update(test_type="Discharge EIS", test_conditions={"saturated": saturated})
            return self.save_header(device, test, tester, is_run_end=end)

        second_end = record(25, end=True)
        first = record(8, saturated=True)
        self.assertEqual(main.test_detail(first)["run_id"], second_end)
        first_end = record(10, end=True)
        second = record(12)
        for unrelated in (record(26), record(9, tester="CC2"), record(9, channel=3)):
            self.assertIsNone(main.test_detail(unrelated)["run_id"])
        self.assertEqual(main.test_detail(first)["run_id"], first_end)
        self.assertEqual(main.test_detail(second)["run_id"], second_end)
        self.assertEqual(main.test_detail(second)["run_end_voltage"], {"value": 2.84, "unit": "V"})
        battery = main.batteries(unassigned=True)["batteries"]
        self.assertEqual(len(battery), 1)
        self.assertEqual(battery[0]["measurement_count"], 5)
        self.assertEqual(battery[0]["run_end_count"], 2)

        def ids(q="", **filters):
            return {row["pair_id"] for row in main.list_tests(q, **filters)["tests"]}

        self.assertEqual(ids(run_id=first_end), {first, first_end})
        self.assertEqual(ids(kind="run_end"), {first_end, second_end})
        self.assertEqual(ids("type:charge"), set())
        self.assertEqual(ids('project:"Heat OR Cold" AND (saturated:true OR tester:unknown)'), {first})
        self.assertEqual(ids("family:NMC622 OR tester:CC1", run_id=first_end, saturated=True), {first})
        self.assertEqual(ids("saturated:true OR channel:2 AND kind:run_end"), {first, first_end, second_end})
        self.assertEqual(ids("(saturated:true OR channel:2) AND kind:run_end"), {first_end, second_end})
        self.assertEqual(ids("operator:Operator A AND type:discharge", run_id=second_end), {second})
        self.assertEqual(ids('operator:"%_"'), set())
        self.assertEqual(main.list_tests(limit=1)["has_more"], True)
