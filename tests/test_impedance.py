import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.io import savemat

from app import mat_header, mat_worker
from app.impedance import MAX_POINTS, extract_impedance


NAME = "CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat"


def export(**fields):
    stream = BytesIO()
    savemat(stream, fields, do_compression=True)
    stream.seek(0)
    return stream


def upload_reply(stream):
    request = json.dumps([NAME, None]).encode() + b"\n" + stream.getvalue()
    return json.loads(mat_worker._parse(BytesIO(request), len(request)))


class UploadSpectrumTests(unittest.TestCase):
    def test_spectrum_and_header_share_a_single_decode(self):
        stream = export(EIS_n={
            "EIS": np.array([3 + 2j, 0.02 - 0.001j])[:, None],
            "theFreqs": [100, 1], "I_avg": 2.5, "EIS_bak": [7j, 8j],
        })
        expected = extract_impedance(stream)
        with patch.object(mat_header, "loadmat", wraps=mat_header.loadmat) as load, \
                patch.object(mat_worker, "extract_impedance", side_effect=AssertionError):
            reply = upload_reply(stream)
        load.assert_called_once()
        self.assertEqual(reply["spectrum"], expected)
        self.assertFalse(reply["is_run_end"])
        header = reply["header"]
        self.assertEqual(header["test"]["signal_parameters"]["test_current_avg"]["value"], 2.5)
        self.assertNotIn("spectrum", header)

    def test_single_points_and_absent_frequencies_match_on_demand(self):
        for eis in ({"EIS": [1j]}, {"EIS": [2.0], "theFreqs": [0]}, {"EIS": [3j, 8j]}):
            with self.subTest(eis=eis):
                stream = export(EIS_n=eis)
                self.assertEqual(upload_reply(stream)["spectrum"], extract_impedance(stream))

    def test_invalid_or_missing_optional_spectrum_keeps_header(self):
        for eis in ({"EIS_bak": [1j]}, {"EIS": np.ones(MAX_POINTS + 1)},
                    {"EIS": [np.nan, 2j]}, {"EIS": [1j, 2j], "theFreqs": [30]},
                    {"EIS": [1j], "theFreqs": [-1]}, {"EIS": {"bad": 1}},
                    {"EIS": np.ones((2, 2))}):
            with self.subTest(eis=eis):
                reply = upload_reply(export(EIS_n=eis))
                self.assertEqual(set(reply), {"header", "is_run_end"})
                self.assertFalse(reply["is_run_end"])

    def test_combined_reply_respects_existing_byte_budget(self):
        stream = export(EIS_n={"EIS": np.arange(500) + 1j})
        with patch.object(mat_worker, "MAX_METADATA_BYTES", 1500):
            reply = upload_reply(stream)
        self.assertEqual(set(reply), {"header", "is_run_end"})
        self.assertEqual(reply["header"], upload_reply(stream)["header"])

    def test_api_accepts_older_workers_and_discards_invalid_optional_data(self):
        spectrum = {"real": [1.0], "imag": [-2.0], "frequency_hz": None}
        reply = upload_reply(export(EIS_n={"EIS": [1 - 2j]}))
        self.assertEqual(reply.pop("spectrum"), spectrum)
        header = reply["header"]
        for extra in ({}, {"spectrum": {**spectrum, "imag": [True]}},
                      {"spectrum": spectrum, "is_run_end": True}):
            with self.subTest(extra=extra), patch.object(mat_worker, "_request", return_value={**reply, **extra}):
                self.assertEqual(mat_worker.parse_mat_with_spectrum(NAME, BytesIO()),
                                 (header, extra.get("is_run_end", False), None))

    def test_explicit_mat_channels_distinguish_measurements_and_endings(self):
        for fields, channel in [
            ({"test": {"channel_number": 2.0}, "EIS_n": {"channel_number": 1}}, 2),
            ({"EIS_n": {"channel_number": 3.0}}, 3),
            ({"EIS_n": {"test": {"channel_number": 4.0}}}, 4),
            ({"U_oc": 3.4, "channel_number": 0.0}, 0),
            ({"U_oc": 3.4, "channel_number": 1.5}, None),
            ({"U_oc": 3.4, "channel_number": 2**31}, None),
            ({"U_oc": 3.4}, None),
        ]:
            with self.subTest(fields=fields):
                reply = upload_reply(export(**fields))
                self.assertEqual(reply["header"]["test"].get("channel_number"), channel)
                self.assertEqual(reply["is_run_end"], "U_oc" in fields)
                self.assertNotIn("spectrum", reply)


class ImpedanceTests(unittest.TestCase):
    def test_isolated_worker_preserves_order_units_and_sign(self):
        data = export(EIS_n={
            "EIS": np.array([0.04 - 0.01j, 0.05 + 0.015j, 0.03j])[:, None],
            "theFreqs": [200, 1, 0.25],
            "EIS_bak": [1j, 2j, 3j],
            "selectedFreqs": [5, 6, 7],
        })
        expected = {"real": [0.04, 0.05, 0.0], "imag": [-0.01, 0.015, 0.03],
                    "frequency_hz": [200, 1, 0.25]}
        self.assertEqual(mat_worker.read_impedance(data), expected)
        self.assertEqual(data.tell(), 0)

    def test_unavailable_frequencies_are_not_invented(self):
        result = extract_impedance(export(EIS_n={"EIS": [1 - 2j, 3j], "selectedFreqs": [4, 8]}))
        self.assertIsNone(result["frequency_hz"])
        self.assertEqual(result["imag"], [-2, 3])

    def test_legacy_nyquist_rows(self):
        raw = [[1 - 2j, 7 + 4j], [123, 456], [100, 0.5]]
        result = extract_impedance(export(Nyquist=raw))
        self.assertEqual(result, {"real": [1, 7], "imag": [-2, 4], "frequency_hz": [100, 0.5]})

    def test_invalid_or_missing_data(self):
        for data in [
            BytesIO(b"not a MAT file"), export(U_oc=2.84), export(Nyquist=[[1j, 2j]]),
            export(EIS_n={"EIS_bak": [1j]}),
            export(EIS_n={"EIS": np.ones((2, 2))}),
            export(EIS_n={"EIS": [1j, 2j], "theFreqs": [100]}),
            export(EIS_n={"EIS": [1j], "theFreqs": [1j]}),
            export(EIS_n={"EIS": [1j], "theFreqs": [-1]}),
            export(EIS_n={"EIS": [np.nan, 2j]}),
            export(EIS_n={"EIS": np.ones(MAX_POINTS + 1)}),
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                extract_impedance(data)

    def test_rejects_bad_worker_output_without_local_fallback(self):
        valid = {"real": [1.0], "imag": [-0.5], "frequency_hz": None}
        with patch.dict(os.environ, MAT_WORKER_URL="http://mat-worker:8010"), \
                patch.object(mat_worker, "_local") as local:
            for altered in [{"imag": []}, {"imag": [float("nan")]}, {"real": [True]},
                            {"frequency_hz": [1.0, 0.5]}, {"extra": "unexpected"}]:
                reply = json.dumps({**valid, **altered}).encode()
                with patch.object(mat_worker, "_remote", return_value=reply):
                    with self.assertRaises(mat_worker.MatWorkerError):
                        mat_worker.read_impedance(BytesIO(b"file"))
            local.assert_not_called()

    def test_instrument_samples(self):
        samples = [
            ("CC1_MCC_NMC622-LD17-I5.2546-Lix2io_2026-02-18_01.54.34.mat",
             784, 57.6684898331, -15.0347327808, 49450.8916667),
            ("SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat",
             645, 0.0500934286126, -0.00619683023561, 9973.64208224),
        ]
        if not all((Path("data") / name).is_file() for name, *_ in samples):
            self.skipTest("requires local MAT exports")
        for name, n, x, y, f in samples:
            with self.subTest(name=name), (Path("data") / name).open("rb") as stream:
                data = mat_worker.read_impedance(stream)
                _, run_end, upload_data = mat_worker.parse_mat_with_spectrum(name, stream)
                self.assertFalse(run_end)
                self.assertEqual(upload_data, data)
                self.assertEqual(stream.tell(), 0)
                self.assertEqual(len(data["real"]), n)
                self.assertAlmostEqual(data["real"][0], x)
                self.assertAlmostEqual(data["imag"][0], y)
                self.assertAlmostEqual(data["frequency_hz"][-1], f, places=5)
