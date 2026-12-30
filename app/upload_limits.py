"""Shared byte limits for the API and the isolated reader."""

import os


def _positive_bytes(name, default):
    value = int(os.environ.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be a positive number of bytes")
    return value


MAX_DATA_BYTES = _positive_bytes("MAX_DATA_BYTES", 64 * 1024 * 1024)
MAX_METADATA_BYTES = _positive_bytes("MAX_METADATA_BYTES", 1024 * 1024)
