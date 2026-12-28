"""Generate a catalog header from a prototype instrument's MATLAB export."""

import math
import re
from datetime import datetime
from numbers import Real
from zoneinfo import ZoneInfo

from scipy.io import loadmat


MODELS = {"SB": "Clarity", "CC": "Sense"}
LOCAL_ZONE = ZoneInfo("Europe/Stockholm")
TEST_FIELDS = ("location", "operator", "procedure_name", "description", "project", "comment")
MEASUREMENT_VARIABLES = ("EIS_n", "n_sep", "nfPDec", "ratesOut", "f_top")
MAT_VARIABLES = (*MEASUREMENT_VARIABLES, "test", "infoStr", *TEST_FIELDS)
EXPORT_NAME = re.compile(
    r"(?P<instrument>(?P<code>SB|CC)(?P<serial>[0-9]+[a-z]*))_[^_]+_"
    r"(?P<scan>(?P<battery>.+)-I(?P<current>[0-9]+(?:\.[0-9]+)?)"
    r"(?P<direction>[CD]?)-Lix(?P<log>2?)(?P<operando>io)?)_"
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}_\d{2}\.\d{2}\.\d{2})\.mat",
    re.IGNORECASE | re.ASCII,
)


def prototype_serial(serial):
    # Replace this convention when production instruments ship.
    return f"0.{serial}"


def device_fields(identifier):
    # Keep the full label as the cell key even for unfamiliar naming conventions.
    device = {"device_id": identifier}
    label, _, serial = identifier.rpartition("-")
    if label and serial.isdigit():
        device["serial_number"] = serial
    else:
        label = identifier
    samsung = re.fullmatch(r"Sam33([A-Za-z0-9]*)", label, re.IGNORECASE)
    if samsung:
        device.update(manufacturer="Samsung SDI", family="33G3")
        if samsung[1]:
            device["batch"] = samsung[1]
    return device


def local_start(timestamp):
    try:
        wall_time = datetime.strptime(timestamp, "%Y-%m-%d_%H.%M.%S")
    except ValueError as exc:
        raise ValueError("Invalid date or time in the MAT filename") from exc
    start = wall_time.replace(tzinfo=LOCAL_ZONE)
    if start.utcoffset() != start.replace(fold=1).utcoffset():
        raise ValueError(
            "Clock change makes this local time ambiguous or invalid. "
            "Upload a JSON header with an explicit UTC offset."
        )
    return start.isoformat()


def read_export(stream):
    try:
        values = loadmat(stream, simplify_cells=True, variable_names=MAT_VARIABLES)
    except Exception as exc:
        raise ValueError("Unable to read MAT file. Use a valid MATLAB v5–v7.2 export.") from exc
    finally:
        stream.seek(0)
    if not any(key in values for key in MEASUREMENT_VARIABLES):
        raise ValueError("No recognized instrument variables in the MAT file")
    return values


def number(values, key):
    value = values.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"Expected a finite number for {key} in the MAT file")
    return float(value)


def test_details(values, eis, defaults):
    """Prefer explicit MAT fields, then labelled infoStr lines, then user defaults."""
    details = {}
    for source in (values.get("test"), eis.get("test"), eis, values):
        if isinstance(source, dict):
            for key in TEST_FIELDS:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    details.setdefault(key, value.strip())
    for source in (eis, values):
        info = source.get("infoStr")
        lines = info.splitlines() if isinstance(info, str) else getattr(info, "flat", ())
        for line in lines:
            if isinstance(line, str):
                label, _, value = line.partition(":")
                key = label.strip().lower().replace(" ", "_")
                if key in TEST_FIELDS and value.strip():
                    details.setdefault(key, value.strip())
    for key in TEST_FIELDS:
        value = defaults.get(key)
        if value and value.strip():
            details.setdefault(key, value.strip())
    return details


def mat_header(filename, stream, defaults=None):
    match = EXPORT_NAME.fullmatch(filename)
    if not match:
        raise ValueError("Expected a Clarity or Sense filename like SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat")
    start = local_start(match["timestamp"])
    values = read_export(stream)
    eis = values.get("EIS_n", {})
    if not isinstance(eis, dict):
        raise ValueError("Expected a single EIS_n measurement per MAT file")

    spacing = {"type": "log" if match["log"] else "lin"}
    if (separation := number(values, "n_sep")) is not None:
        spacing["lin_separation"] = separation
    if match["log"] and (density := number(values, "nfPDec")) is not None:
        spacing["log_separation"] = {"value": density, "unit": "per_decade"}

    parameters = {"spacing": spacing}
    conditions = {}
    for source, key, target, name, unit in (
        (eis, "I_avg", parameters, "test_current_avg", "A"),
        (values, "f_top", parameters, "top_frequency", "Hz"),
        (values, "ratesOut", parameters, "sampling_frequency", "Hz"),
        (eis, "U_sta", conditions, "start_voltage", "V"),
        (eis, "U_sto", conditions, "end_voltage", "V"),
    ):
        value = number(source, key)
        if value is not None:
            target[name] = {"value": value, "unit": unit}
    parameters["peak_current_multiplier"] = {"value": float(match["current"])}

    # Omit the model-specific segment here. The attachment keeps its original name.
    test = {
        **test_details(values, eis, defaults or {}),
        "file_name": f"{match['instrument']}_{match['scan']}_{match['timestamp']}.mat",
        "test_type": "Charge EIS" if match["direction"].upper() == "C" else "Discharge EIS",
        "start_time": start,
        "timezone": LOCAL_ZONE.key,
        "signal_parameters": parameters,
    }
    if conditions:
        test["test_conditions"] = conditions
    if match["operando"]:
        test["procedure_name"] = "In Operando Scan"
    return {
        "schema_version": "1.0",
        "instrument": {
            "tester_id": match["instrument"],
            "model": MODELS[match["code"].upper()],
            "serial_number": prototype_serial(match["serial"]),
        },
        "device": device_fields(match["battery"]),
        "test": test,
    }
