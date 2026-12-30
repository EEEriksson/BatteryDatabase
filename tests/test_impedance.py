import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.io import savemat

from app import mat_worker
from app.impedance import MAX_POINTS, extract_impedance


def export(**fields):
    stream = BytesIO()
    savemat(stream, fields, do_compression=True)
    stream.seek(0)
    return stream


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
                self.assertEqual(len(data["real"]), n)
                self.assertAlmostEqual(data["real"][0], x)
                self.assertAlmostEqual(data["imag"][0], y)
                self.assertAlmostEqual(data["frequency_hz"][-1], f, places=5)
