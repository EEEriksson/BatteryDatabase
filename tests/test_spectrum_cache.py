import math
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zlib

from app import spectrum_cache as cache
from app.impedance import MAX_POINTS


class SpectrumCacheTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = root / "cache"
        self.enterContext(patch.dict(os.environ, SPECTRUM_CACHE_DIR=str(self.directory)))
        self.source = root / "data.bin"
        self.source.write_bytes(b"MAT")
        self.pair = uuid4()
        self.entry = self.directory / self.pair.hex[:2] / self.pair.hex[2] / (self.pair.hex + ".nyq")
        self.data = {"real": [1.0000000000000002, -0.0], "imag": [-2.0, 5e-324], "frequency_hz": [4.1, 0.0]}

    def test_lossless_round_trip_including_signed_zero_and_optional_frequencies(self):
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        cache.put_spectrum(self.pair, self.source, self.data)
        self.assertTrue(self.entry.is_file())
        result = cache.get_spectrum(str(self.pair), self.source)
        self.assertEqual(result, self.data)
        self.assertEqual(math.copysign(1, result["real"][1]), -1)
        other = dict(self.data, frequency_hz=None)
        cache.put_spectrum(str(self.pair), self.source, other)
        self.assertEqual(cache.get_spectrum(self.pair, self.source), other)
        self.assertEqual(self.source.read_bytes(), b"MAT")

    def test_largest_supported_spectrum_and_invalid_input(self):
        data = {"real": [0.0] * MAX_POINTS, "imag": [-2.0] * MAX_POINTS, "frequency_hz": [3.0] * MAX_POINTS}
        cache.put_spectrum(self.pair, self.source, data)
        self.assertEqual(cache.get_spectrum(self.pair, self.source), data)
        cache.put_spectrum(self.pair, self.source, dict(self.data, imag=[math.nan, 2.0]))
        self.assertEqual(cache.get_spectrum(self.pair, self.source), data)

    def test_modified_replaced_and_missing_originals_are_misses(self):
        cache.put_spectrum(self.pair, self.source, self.data)
        modified = self.source.stat().st_mtime_ns
        os.utime(self.source, ns=(modified, modified + 5_000_000_000))
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        self.source.write_bytes(b"longer")
        os.utime(self.source, ns=(modified, modified))
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        self.source.unlink()
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        cache.put_spectrum(self.pair, self.source, self.data)
        self.assertFalse(self.source.exists())

    def test_rejects_bad_version_wrong_id_nonfinite_and_oversized_entries(self):
        cache.put_spectrum(self.pair, self.source, self.data)
        blob = self.entry.read_bytes()
        raw = zlib.decompress(blob)
        for invalid in (
            b"broken", blob[:-1], blob + b"extra", zlib.compress(b""),
            zlib.compress(b"OLD!" + raw[4:]),
            zlib.compress(raw[:4] + uuid4().bytes + raw[20:]),
            zlib.compress(raw[:-8] + struct.pack("<d", math.inf)),
            zlib.compress(raw[:-1]), zlib.compress(bytes(cache._MAX_RAW * 2)),
            bytes(cache._MAX_FILE + 1),
        ):
            self.entry.write_bytes(invalid)
            self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        cache.put_spectrum(self.pair, self.source, self.data)
        self.assertEqual(cache.get_spectrum(self.pair, self.source), self.data)

    def test_write_failures_preserve_complete_entry_and_clean_up_temporary_file(self):
        cache.put_spectrum(self.pair, self.source, self.data)
        with patch.object(cache.os, "replace", side_effect=OSError("disk full")):
            cache.put_spectrum(self.pair, self.source, dict(self.data, frequency_hz=None))
        self.assertEqual(list(self.entry.parent.iterdir()), [self.entry])
        self.assertEqual(cache.get_spectrum(self.pair, self.source), self.data)

    def test_invalid_ids_disabled_and_unavailable_cache(self):
        for key in ("../escape", None):
            cache.put_spectrum(key, self.source, self.data)
            self.assertIsNone(cache.get_spectrum(key, self.source))
        with patch.dict(os.environ, SPECTRUM_CACHE_DIR=""):
            cache.put_spectrum(self.pair, self.source, self.data)
            self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        self.assertFalse(self.directory.exists())
        self.directory.write_bytes(b"file")
        cache.put_spectrum(self.pair, self.source, self.data)
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        self.assertEqual(self.directory.read_bytes(), b"file")

    def test_symlinks_do_not_redirect_cache_io(self):
        outside = self.source.parent / "outside"
        outside.mkdir()
        self.directory.mkdir()
        try:
            (self.directory / self.pair.hex[:2]).symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        cache.put_spectrum(self.pair, self.source, self.data)
        self.assertIsNone(cache.get_spectrum(self.pair, self.source))
        self.assertEqual(list(outside.iterdir()), [])
