"""Rebuildable cache for immutable uploads. Only the API sees this directory."""

import os
from pathlib import Path
import stat
import struct
import tempfile
from uuid import UUID
import zlib

from app.impedance import MAX_POINTS, valid_spectrum
from app.upload_limits import MAX_DATA_BYTES


# Version, pair UUID, original size and modification time, sample count, column count.
# Keep the header inside the checksummed stream alongside the signed float64 columns.
_VERSION = b"NYQ1"
_HEADER = struct.Struct("<4s16sQqHB")
_MAX_RAW = _HEADER.size + 3 * MAX_POINTS * 8
_MAX_FILE = _MAX_RAW + 1024  # Allow zlib framing for incompressible samples.
_CACHE_ERRORS = (OSError, ValueError, TypeError, OverflowError, struct.error, zlib.error)


def _location(pair_id, path: Path, *, create):
    root = os.getenv("SPECTRUM_CACHE_DIR", ".spectrum-cache")
    if not root:
        return None
    pair = UUID(str(pair_id))
    source = Path(path).lstat()
    if not stat.S_ISREG(source.st_mode) or source.st_size > MAX_DATA_BYTES:
        return None
    directory = Path(root)
    for part in ("", pair.hex[:2], pair.hex[2]):
        directory /= part
        if directory.is_symlink():
            return None
        if create:
            directory.mkdir(mode=0o700, parents=not part, exist_ok=True)
    target = directory / (pair.hex + ".nyq")
    if target.is_symlink():
        return None
    return target, (_VERSION, pair.bytes, source.st_size, source.st_mtime_ns)


def get_spectrum(pair_id, path: Path) -> dict | None:
    """Treat stale, corrupt, missing or inaccessible entries as ordinary misses."""
    try:
        location = _location(pair_id, path, create=False)
        if not location:
            return None
        target, identity = location
        if not target.is_file():
            return None
        with target.open("rb") as stream:
            blob = stream.read(_MAX_FILE + 1)
        if len(blob) > _MAX_FILE:
            return None
        decoder = zlib.decompressobj()
        raw = decoder.decompress(blob, _MAX_RAW + 1)
        if not decoder.eof or decoder.unused_data or len(raw) > _MAX_RAW:
            return None
        header = _HEADER.unpack_from(raw)
        count, columns = header[-2:]
        if header[:-2] != identity or not 1 <= count <= MAX_POINTS or columns not in (2, 3):
            return None
        if len(raw) != _HEADER.size + count * columns * 8:
            return None
        values = struct.unpack_from(f"<{count * columns}d", raw, _HEADER.size)
        data = {
            "real": list(values[:count]),
            "imag": list(values[count:2 * count]),
            "frequency_hz": list(values[2 * count:]) if columns == 3 else None,
        }
        return data if valid_spectrum(data) else None
    except _CACHE_ERRORS:
        return None


def put_spectrum(pair_id, path: Path, data: dict) -> None:
    """Publish a complete file atomically. Cache failures must never fail an upload."""
    try:
        if not valid_spectrum(data):
            return
        location = _location(pair_id, path, create=True)
        if not location:
            return
        target, identity = location
        columns = [data["real"], data["imag"]]
        if data["frequency_hz"] is not None:
            columns.append(data["frequency_hz"])
        count = len(columns[0])
        header = _HEADER.pack(*identity, count, len(columns))
        blob = zlib.compress(header + b"".join(struct.pack(f"<{count}d", *v) for v in columns))
        tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
        try:
            with tmp:
                tmp.write(blob)
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    except _CACHE_ERRORS:
        return
