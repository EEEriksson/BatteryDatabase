"""Extract one impedance spectrum in acquisition order, preserving the sign of Im(Z)."""

import math


# Bound the chart work and the Python lists before converting from NumPy.
# The worker's separate JSON byte limit also applies to the complete response.
MAX_POINTS = 10_000


def valid_spectrum(value):
    """Validate the JSON received across the worker boundary."""
    if not isinstance(value, dict) or value.keys() != {"real", "imag", "frequency_hz"}:
        return False
    real, imag, hz = value["real"], value["imag"], value["frequency_hz"]
    if not isinstance(real, list) or not 1 <= len(real) <= MAX_POINTS:
        return False
    for column in (real, imag) if hz is None else (real, imag, hz):
        if not isinstance(column, list) or len(column) != len(real):
            return False
        # Extractor converts each column to float64, including integer-valued frequencies.
        if not all(type(x) is float and math.isfinite(x) for x in column):
            return False
    return hz is None or all(f >= 0 for f in hz)


def _vector(array):
    import numpy as np

    # simplify_cells=True on the upload path unwraps a one-point vector.
    if isinstance(array, (float, complex, int, np.number)):
        array = np.asarray(array)
    if (not isinstance(array, np.ndarray) or array.dtype.kind not in "iufc"
            or array.ndim > 2 or (array.ndim == 2 and 1 not in array.shape) or not array.size):
        raise ValueError("Expected a single, non-empty numeric spectrum")
    if array.size > MAX_POINTS:
        raise ValueError(f"Spectrum exceeds the chart limit of {MAX_POINTS:,} points")
    return array.reshape(-1)


def extract_impedance(stream):
    """Worker only. Read the original complex values, never the backup or FFT indices."""
    from scipy.io import loadmat

    try:
        values = loadmat(stream, variable_names=("EIS_n", "Nyquist"))
    except Exception as exc:
        raise ValueError("Unable to read a MATLAB v5–v7.2 spectrum from this file") from exc

    eis = values.get("EIS_n")
    fields = getattr(getattr(eis, "dtype", None), "names", None) or ()
    if "EIS" in fields:
        if eis.size != 1:
            raise ValueError("Expected one EIS_n measurement")
        z = _vector(eis["EIS"].item())
        hz = _vector(eis["theFreqs"].item()) if "theFreqs" in fields else None
    elif "Nyquist" in values:
        # BatixtLoad.m reads the complex impedance from MATLAB row 1 and Hz from row 3.
        matrix = values["Nyquist"]
        if getattr(matrix, "ndim", 0) != 2 or matrix.shape[0] < 3:
            raise ValueError("Expected impedance and frequency in Nyquist rows 1 and 3")
        z = _vector(matrix[0, :])
        hz = _vector(matrix[2, :]).real
    else:
        raise ValueError("This MAT file does not contain a supported impedance spectrum")

    return _spectrum(z, hz)


def spectrum_from_eis(eis):
    """Worker only. Use the already decoded EIS_n from a direct MAT upload."""
    z = _vector(eis["EIS"])
    hz = _vector(eis["theFreqs"]) if "theFreqs" in eis else None
    return _spectrum(z, hz)


def _spectrum(z, hz):
    if hz is not None and (len(hz) != len(z) or hz.imag.any()):
        raise ValueError("Expected one real frequency per impedance value")
    result = {
        "real": z.real.astype(float, copy=False).tolist(),
        "imag": z.imag.astype(float, copy=False).tolist(),
        "frequency_hz": None if hz is None else hz.real.astype(float, copy=False).tolist(),
    }
    if not valid_spectrum(result):
        raise ValueError("Expected finite impedance values and nonnegative frequencies")
    return result
