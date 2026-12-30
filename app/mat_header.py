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
MAT_VARIABLES = (
    *MEASUREMENT_VARIABLES, "test", "infoStr", *TEST_FIELDS,
    "device", "U_oc", "I_gain", "I_peak", "sat", "channel_number",
)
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


def device_fields(identifier, values, defaults):
    """Keep the per-cell label separate from the manufacturer's batch."""
    device = {"device_label": identifier}
    family = {"attributes": {}}
    label, _, serial = identifier.rpartition("-")
    if label and serial.isdigit():
        device["internal_serial"] = serial
    else:
        label = identifier
    samsung = re.fullmatch(r"Sam33([A-Za-z0-9]*)", label, re.IGNORECASE)
    nmc = re.fullmatch(r"(NMC\d+)-([A-Za-z0-9]+)", identifier, re.IGNORECASE)
    if samsung:
        # Family specifications supplied in data/example_instrument_upload.json.
        family.update(value="33G3", family="33G3", manufacturer="Samsung SDI", model="INR18650")
        family["attributes"] = {
            "Device Form Factor": {"value": "18650"},
            "Device Chemistry Common Name": {"value": "NMC"},
            "Nominal Capacity": {"value": 3.3, "unit": "Ah"},
            "Cell Mass": {"value": 46.5, "unit": "g"},
            "Nominal cell voltage": {"value": 3.6, "unit": "V"},
            "Max cell voltage": {"value": 4.2, "unit": "V"},
            "Lower Voltage Limit": {"value": 2.5, "unit": "V"},
        }
        if samsung[1] and samsung[1].upper() != "G3":
            family["batch"] = samsung[1]
        if "internal_serial" in device:
            device["device_label"] = f"Sam33G3-{serial}"
    elif nmc:
        family.update(value=nmc[1].upper(), family=nmc[1].upper())
        family["attributes"]["Device Chemistry Common Name"] = {"value": "NMC"}
        device["internal_serial"] = nmc[2]

    source = values.get("device", {})
    if not isinstance(source, dict):
        source = {}
    supplied = source.get("family", {})
    if isinstance(supplied, dict):
        for key in ("manufacturer", "model", "value", "family", "batch", "production_date"):
            if isinstance(supplied.get(key), str) and supplied[key].strip():
                family[key] = supplied[key].strip()
        if isinstance(supplied.get("attributes"), dict):
            family["attributes"].update(supplied["attributes"])
    for key in ("manufacturer", "production_date"):
        if defaults.get(key):
            family.setdefault(key, defaults[key])
    device["family"] = family
    for key, fields in (("age", ("description", "cycles", "unit")), ("project", ("name", "customer"))):
        obj = source.get(key)
        if isinstance(obj, dict):
            entry = {field: obj[field] for field in fields if field in obj}
            if entry:
                device[key] = entry
    for field, section, key in (
        ("device_project", "project", "name"), ("customer", "project", "customer"),
        ("age_description", "age", "description"), ("cycles", "age", "cycles"),
    ):
        if defaults.get(field) not in (None, ""):
            device.setdefault(section, {}).setdefault(key, defaults[field])
    age = device.get("age", {})
    if "cycles" in age:
        # MATLAB often encodes a whole number as a double.
        cycles = number(age, "cycles")
        if cycles is None or cycles < 0 or not cycles.is_integer():
            raise ValueError("Expected a nonnegative whole number of cycles")
        age["cycles"] = int(cycles)
        age.setdefault("unit", "cycles")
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
    if "U_oc" not in values and not any(key in values for key in MEASUREMENT_VARIABLES):
        raise ValueError("No recognized instrument variables in the MAT file")
    return values


def number(values, key):
    value = values.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"Expected a finite number for {key} in the MAT file")
    return float(value)


def info_fields(values, eis):
    fields = {}
    for source in (eis, values):
        info = source.get("infoStr")
        lines = info.splitlines() if isinstance(info, str) else getattr(info, "flat", ())
        for line in lines:
            if isinstance(line, str):
                label, _, value = line.partition(":")
                if value.strip():
                    fields.setdefault(label.strip().lower().replace(" ", "_"), value.strip())
    return fields


def test_details(values, eis, info, defaults):
    """Prefer explicit MAT fields, then labelled infoStr lines, then user defaults."""
    details = {}
    for source in (values.get("test"), eis.get("test"), eis, values, info, defaults):
        if isinstance(source, dict):
            # MATLAB often encodes whole channel numbers as doubles. Never infer
            # the channel from the tester name or the battery's serial number.
            channel = source.get("channel_number")
            if (isinstance(channel, Real) and not isinstance(channel, bool)
                    and -(2**31) <= channel < 2**31 and float(channel).is_integer()):
                details.setdefault("channel_number", int(channel))
            for key in TEST_FIELDS:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    details.setdefault(key, value.strip())
    return details


def mat_header(filename, stream, defaults=None):
    """Return only the JSON fields defined by the instrument header."""
    header, _ = mat_export(filename, stream, defaults)
    return header


def mat_export(filename, stream, defaults=None):
    """Return the header and a catalog-only flag for a final-state file."""
    header, run_end, _ = mat_export_with_eis(filename, stream, defaults)
    return header, run_end


def mat_export_with_eis(filename, stream, defaults=None):
    """Keep the original EIS_n available inside the worker without a second loadmat."""
    match = EXPORT_NAME.fullmatch(filename)
    if not match:
        raise ValueError("Expected a Clarity or Sense filename like SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat")
    start = local_start(match["timestamp"])
    values = read_export(stream)
    eis = values.get("EIS_n", {})
    if not isinstance(eis, dict):
        raise ValueError("Expected a single EIS_n measurement per MAT file")
    defaults = defaults or {}
    info = info_fields(values, eis)
    # Omit the model-specific segment here. The attachment keeps its original name.
    test = {
        **test_details(values, eis, info, defaults),
        "file_name": f"{match['instrument']}_{match['scan']}_{match['timestamp']}.mat",
        "start_time": start,
        "timezone": LOCAL_ZONE.key,
    }
    if match["operando"]:
        test["procedure_name"] = "In Operando Scan"
    header = {
        "schema_version": "1.0",
        "instrument": {
            "tester_id": match["instrument"],
            "model": MODELS[match["code"].upper()],
            "serial_number": prototype_serial(match["serial"]),
        },
        "device": device_fields(match["battery"], values, defaults),
        "test": test,
    }
    # Ordinary spectra also contain U_oc. Only a state-only export closes a run.
    if not any(key in values for key in MEASUREMENT_VARIABLES):
        test["test_conditions"] = {"end_voltage": {"value": number(values, "U_oc"), "unit": "V"}}
        return header, True, {}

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
    if "sat" in eis or "sat" in values:
        sat = eis.get("sat", values.get("sat"))
        if isinstance(sat, str):
            sat = {"true": 1, "false": 0}.get(sat.strip().lower())
        if not isinstance(sat, Real) or sat not in (0, 1):
            raise ValueError("Expected a binary saturation flag in the MAT file")
        conditions["saturated"] = bool(sat)
    if "testtime" in info:
        duration = float(info["testtime"])
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("Invalid TestTime in the MAT file")
        parameters["duration"] = {"value": duration, "unit": "s"}
    gain = number(values if "I_gain" in values else eis, "I_gain")
    if gain is not None:
        parameters["test_current_peak"] = {"value": float(match["current"]) * gain, "unit": "A"}
    elif (peak := number(eis if "I_peak" in eis else values, "I_peak")) is not None:
        parameters["test_current_peak"] = {"value": peak, "unit": "A"}
    # Without a gain or explicit peak, the multiplier stays in test.file_name.

    test["test_type"] = "Charge EIS" if match["direction"].upper() == "C" else "Discharge EIS"
    test["signal_parameters"] = parameters
    if conditions:
        test["test_conditions"] = conditions
    return header, False, eis
