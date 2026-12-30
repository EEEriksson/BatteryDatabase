import asyncio
from typing import Annotated, Literal
from uuid import UUID, uuid4
from fastapi import Query
from fastapi.responses import FileResponse, JSONResponse
import json
import logging
import math
import os
import re
import shutil
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import date, datetime
from pathlib import Path
from threading import BoundedSemaphore
from io import BytesIO

import psycopg2
from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import run_edits, spectrum_cache, upload_limits
from app.mat_worker import MatWorkerError, parse_mat_with_spectrum, read_impedance
from app.upload_form import UploadRoute, check_stream
from app.upload_storage import pair_paths
from app.search import SearchError
from app.database import (
    get_db_connection, search_tests, find_test, find_spectrum_files,
    list_batteries, list_providers, list_runs,
    get_or_create_cell,
    get_or_create_instrument,
    get_tests_by_instrument,
    get_tests_by_user,
    save_pair_to_db,
)

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads"))
MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
RUN_INACTIVITY_MINUTES = int(os.getenv("RUN_INACTIVITY_MINUTES", "10"))
if not 1 <= RUN_INACTIVITY_MINUTES <= 525600:
    raise ValueError("RUN_INACTIVITY_MINUTES must be a positive number of minutes up to one year")


@asynccontextmanager
async def lifespan(app: FastAPI):
    migrations = sorted(MIGRATIONS.glob('*.sql'))
    for attempt in range(5):
        try:
            with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
                for migration in migrations:
                    cur.execute(migration.read_text(encoding="utf-8"))
                cur.execute("UPDATE run_settings SET inactivity_minutes = %s WHERE inactivity_minutes <> %s",
                            (RUN_INACTIVITY_MINUTES, RUN_INACTIVITY_MINUTES))
                cur.execute("""
                    INSERT INTO users (user_id, username)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'alice')
                    ON CONFLICT (user_id) DO NOTHING;
                """)
            break
        except psycopg2.OperationalError:
            if attempt == 4:
                raise
            await asyncio.sleep(2)

    yield


app = FastAPI(lifespan=lifespan)
uploads = APIRouter(route_class=UploadRoute)


@app.exception_handler(SearchError)
async def search_error(request, exc):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


def validate_device(device):
    family = device.get("family", {})
    if isinstance(family, str):  # Earlier nested headers used a family name.
        family = {}
    age = device.get("age", {})
    project = device.get("project", {})
    for obj, prefix, keys in (
        (device, "device", ("device_label", "internal_serial", "manufacturer", "model")),
        (family, "device.family", ("value", "manufacturer", "model", "family", "batch")),
        (age, "device.age", ("description", "unit")),
        (project, "device.project", ("name", "customer")),
    ):
        if not isinstance(obj, dict):
            raise HTTPException(400, f"{prefix} must be an object")
        for key in keys:
            if key in obj and not isinstance(obj[key], str):
                raise HTTPException(400, f"{prefix}.{key} must be text")
    if "production_date" in family:
        try:
            date.fromisoformat(family["production_date"])
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, "Invalid device.family.production_date") from exc
    if "cycles" in age and (type(age["cycles"]) is not int or age["cycles"] < 0):
        raise HTTPException(400, "device.age.cycles must be a nonnegative integer")
    for obj, prefix in ((device, "device"), (family, "device.family")):
        attrs = obj.get("attributes", {})
        if not isinstance(attrs, dict):
            raise HTTPException(400, f"{prefix}.attributes must be an object")
        for key, item in attrs.items():
            if (not isinstance(item, dict) or "value" not in item
                    or not isinstance(item.get("unit", ""), str)):
                raise HTTPException(400, f"Invalid {prefix} attribute: {key}")


def validate_nested_test(device, test):
    validate_device(device)
    for key in ("file_name", "timezone", "location", "operator", "test_type",
                "procedure_name", "description", "project", "comment"):
        if key in test and not isinstance(test[key], str):
            raise HTTPException(400, f"test.{key} must be text")
    channel = test.get("channel_number", 0)
    if type(channel) is not int or not -(2**31) <= channel < 2**31:
        raise HTTPException(400, "test.channel_number must be a 32-bit integer")

    for section in ("test_conditions", "signal_parameters"):
        items = test.get(section, {})
        if not isinstance(items, dict):
            raise HTTPException(400, f"test.{section} must be an object")
        for key, item in items.items():
            path = f"test.{section}.{key}"
            if section == "test_conditions" and key == "saturated" and not isinstance(item, dict):
                if type(item) is not bool and item not in ("true", "false", "true|false"):
                    raise HTTPException(400, f"{path} must be true or false")
                continue
            if not isinstance(item, dict):
                raise HTTPException(400, f"{path} must be an object")
            if section == "signal_parameters" and key == "spacing":
                if not isinstance(item.get("type"), str):
                    raise HTTPException(400, f"{path}.type must be text")
                if type(item.get("lin_separation", 0)) not in (int, float):
                    raise HTTPException(400, f"{path}.lin_separation must be numeric")
                if "log_separation" not in item:
                    continue
                item = item["log_separation"]
                path += ".log_separation"
                if not isinstance(item, dict) or type(item.get("value")) not in (int, float):
                    raise HTTPException(400, f"{path} requires a numeric value")
            if "value" not in item or not isinstance(item.get("unit", ""), str):
                raise HTTPException(400, f"{path} requires a value and optional text unit")


@app.get("/upload-limits")
def file_limits():
    return {"max_data_bytes": upload_limits.MAX_DATA_BYTES,
            "max_metadata_bytes": upload_limits.MAX_METADATA_BYTES}


@uploads.post("/upload-mat")
def upload_mat_files(
    data_file: Annotated[list[UploadFile], File()],
    location: Annotated[str, Form()] = "",
    operator: Annotated[str, Form()] = "",
    procedure_name: Annotated[
        Literal["", "Single Scan", "OCV Scan", "Alternating Scan", "In Operando Scan"], Form()
    ] = "",
    description: Annotated[str, Form()] = "",
    project: Annotated[str, Form()] = "",
    comment: Annotated[str, Form()] = "",
    manufacturer: Annotated[str, Form()] = "",
    device_project: Annotated[str, Form()] = "",
    customer: Annotated[str, Form()] = "",
    production_date: Annotated[date | None, Form()] = None,
    age_description: Annotated[str, Form()] = "",
    cycles: Annotated[int | None, Form(ge=0)] = None,
):
    """Repeat data_file to upload a batch. Shared entries fill missing test and device fields."""
    defaults = {
        "location": location, "operator": operator, "procedure_name": procedure_name,
        "description": description, "project": project, "comment": comment,
        "manufacturer": manufacturer.strip(), "device_project": device_project.strip(),
        "customer": customer.strip(), "age_description": age_description.strip(),
        "cycles": cycles, "production_date": production_date.isoformat() if production_date else None,
    }
    if len(data_file) == 1:
        return upload_mat(data_file[0], defaults)

    results = []
    for upload in data_file:
        try:
            result = upload_mat(upload, defaults)
        except HTTPException as exc:
            result = {"status": "error", "detail": exc.detail}
        except (OSError, psycopg2.Error):
            logging.exception("Failed to store a MAT file in a batch")
            result = {"status": "error", "detail": "Unable to save this test. Check server logs."}
        results.append({"filename": original_name(upload, "unnamed"), **result})
    return {"results": results}


def upload_mat(data_file: UploadFile, defaults=None):
    check_stream("data_file", data_file.file)
    filename = original_name(data_file, "")
    try:
        header, is_run_end, spectrum = parse_mat_with_spectrum(filename, data_file.file, defaults)
        content = json.dumps(header, indent=2, allow_nan=False).encode("utf-8")
    except MatWorkerError as exc:
        raise HTTPException(503, "MAT reader unavailable or timed out. Please retry.") from exc
    except TypeError as exc:
        raise HTTPException(400, "Unsupported MAT value in the generated header") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with BytesIO(content) as stream:
        metadata = UploadFile(stream, filename=filename[:-4] + ".json")
        return store_file_pair(metadata, data_file, is_run_end=is_run_end, spectrum=spectrum)


@uploads.post("/upload-pair")
def upload_file_pair(
    metadata_file: UploadFile = File(...),
    data_file: UploadFile = File(...),
):
    return store_file_pair(metadata_file, data_file)


app.include_router(uploads)


def store_file_pair(metadata_file: UploadFile, data_file: UploadFile, *, is_run_end=False, spectrum=None):
    check_stream("data_file", data_file.file)
    check_stream("metadata_file", metadata_file.file)
    metadata_content = metadata_file.file.read()
    try:
        metadata = json.loads(metadata_content)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, "Metadata must be valid JSON") from exc
    if not isinstance(metadata, dict):
        raise HTTPException(400, "Metadata must be a JSON object")

    nested = isinstance(metadata.get("instrument"), dict) or isinstance(metadata.get("device"), dict)
    user_id = metadata.get("user_id")
    if nested:
        instrument = metadata.get("instrument")
        device = metadata.get("device")
        test = metadata.get("test", {})
        if not all(isinstance(obj, dict) for obj in (instrument, device, test)):
            raise HTTPException(400, "Expected instrument, device and optional test objects")
        instrument_name = instrument.get("model")
        cell_name = device.get("device_label", device.get("device_id"))
        for field, value in (("instrument.model", instrument_name),
                             ("device.device_label or device.device_id", cell_name)):
            if not isinstance(value, str) or not value.strip():
                raise HTTPException(400, f"Missing or invalid {field}")
        for key in ("tester_id", "serial_number", "location", "firmware_version"):
            if key in instrument and not isinstance(instrument[key], str):
                raise HTTPException(400, f"instrument.{key} must be text")
        if "last_calibration_date" in instrument:
            try:
                date.fromisoformat(instrument["last_calibration_date"])
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, "Invalid last_calibration_date") from exc
        validate_nested_test(device, test)
        experiment_name = test.get("test_name", metadata.get("experiment_name", test.get("file_name") or cell_name))
        if not isinstance(experiment_name, str) or not experiment_name.strip():
            raise HTTPException(400, "Invalid test name")
        measurement_time = test.get("start_time", metadata.get("timestamp", metadata.get("date")))
    else:
        username = metadata.get("username", metadata.get("user_name", ""))
        instrument_name = metadata.get("instrument_name", "")
        experiment_name = metadata.get("experiment_name", "Untitled")
        for value in (username, instrument_name):
            if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value.strip()):
                raise HTTPException(400, "Invalid characters in username or instrument")
        instrument_name = instrument_name.strip()
        if not isinstance(experiment_name, str) or not re.fullmatch(
            r'[^/\\:*?"<>|\x00-\x1f]+', experiment_name
        ):
            raise HTTPException(400, "Invalid experiment name")

        # Accept both the fixture's timestamp field and the original API's date field.
        measurement_time = metadata.get("timestamp", metadata.get("date"))
        cell_name = metadata.get("cell_name")
        if cell_name is not None and not isinstance(cell_name, str):
            raise HTTPException(400, "Invalid cell name")

    measured_at = None
    if not nested or measurement_time is not None:
        try:
            measured_at = datetime.fromisoformat(measurement_time.strip())
            if measured_at.utcoffset() is None:
                raise ValueError("Missing UTC offset")
        except (AttributeError, ValueError) as exc:
            raise HTTPException(400, "Measurement time must be ISO 8601 with a UTC offset") from exc

    try:
        if user_id is not None or not nested:
            user_id = str(UUID(str(user_id)))
        header_json = json.dumps(metadata, allow_nan=False)
    except ValueError as exc:
        raise HTTPException(400, "Invalid user UUID or non-finite JSON value") from exc
    instrument_id = get_or_create_instrument(instrument_name)
    cell_id = get_or_create_cell(cell_name) if cell_name else None

    if nested:
        # Never use instrument-provided identifiers as filesystem paths.
        metadata_path, data_path = pair_paths(UPLOAD_DIR, uuid4().hex)
    else:
        target_dir = UPLOAD_DIR / instrument_name / measured_at.date().isoformat()
        target_dir.mkdir(parents=True, exist_ok=True)
        time_suffix = measured_at.strftime("%H-%M-%S")
        metadata_path = target_dir / f"{experiment_name}_{time_suffix}_metadata.json"
        data_path = target_dir / f"{experiment_name}_{time_suffix}_data.json"

    created_paths = []
    try:
        with metadata_path.open("xb") as destination:
            created_paths.append(metadata_path)
            destination.write(metadata_content)
        with data_path.open("xb") as destination:
            created_paths.append(data_path)
            shutil.copyfileobj(data_file.file, destination)

        pair_id = save_pair_to_db(
            user_id,
            instrument_id,
            experiment_name,
            str(metadata_path),
            str(data_path),
            cell_id,
            measured_at=measured_at,
            header_json=header_json,
            header_filename=original_name(metadata_file, "header.json"),
            data_filename=original_name(data_file, "data.bin"),
            is_run_end=is_run_end,
        )
    except Exception as exc:
        for path in created_paths:
            path.unlink(missing_ok=True)
        if isinstance(exc, FileExistsError):
            raise HTTPException(409, "An upload already uses this measurement filename") from exc
        if isinstance(exc, psycopg2.IntegrityError):
            raise HTTPException(422, "Check the registered user and test references") from exc
        if isinstance(exc, psycopg2.DataError):
            raise HTTPException(400, "Invalid header values") from exc
        raise

    # Publish only after commit. Cache failure must never remove a committed attachment.
    if spectrum is not None and not is_run_end:
        spectrum_cache.put_spectrum(pair_id, data_path, spectrum)
    return {
        "pair_id": pair_id,
        "status": "success",
        "message": f"Saved. Instrument context resolved to ID: {instrument_id}",
    }


def validate_measurement_range(
    measured_from: datetime | None, measured_before: datetime | None
):
    for bound in (measured_from, measured_before):
        if bound is not None and bound.utcoffset() is None:
            raise HTTPException(422, "Measurement range bounds must include a UTC offset")
    if measured_from is not None and measured_before is not None and measured_from >= measured_before:
        raise HTTPException(422, "measured_from must be earlier than measured_before")


@app.get("/tests/by-instrument/{model_name}")
def list_tests_by_instrument(
    model_name: str,
    measured_from: datetime | None = None,
    measured_before: datetime | None = None,
):
    validate_measurement_range(measured_from, measured_before)
    results = get_tests_by_instrument(model_name, measured_from, measured_before)
    if not results:
        return {"message": f"No tests found generated by instrument '{model_name}'", "tests": []}
    return {"instrument": model_name, "count": len(results), "tests": results}


@app.get("/tests/by-user/{username}")
def list_tests_by_user(
    username: str,
    measured_from: datetime | None = None,
    measured_before: datetime | None = None,
):
    validate_measurement_range(measured_from, measured_before)
    results = get_tests_by_user(username, measured_from, measured_before)
    if not results:
        return {"message": f"No tests found uploaded by user '{username}'", "tests": []}
    return {"user": username, "count": len(results), "tests": results}


def original_name(upload, fallback):
    name = (upload.filename or "").replace("\\", "/").split("/")[-1]
    return name if name.strip(". ") and name.isprintable() else fallback


@app.get("/", include_in_schema=False)
def catalog():
    return FileResponse(Path(__file__).with_name("catalog.html"))


@app.get("/assets/nyquist.js", include_in_schema=False)
def nyquist_script():
    return FileResponse(Path(__file__).with_name("nyquist.js"), media_type="text/javascript")


SearchQuery = Annotated[str, Query(max_length=1000)]
PageLimit = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0)]


@app.get("/providers")
def providers(q: SearchQuery = "", limit: PageLimit = 25, offset: PageOffset = 0):
    rows = list_providers(q, limit + 1, offset)
    return {"providers": rows[:limit], "has_more": len(rows) > limit}


@app.get("/providers/{provider_id}")
def provider_detail(provider_id: UUID):
    rows = list_providers("", 1, 0, provider_id=provider_id)
    if not rows:
        raise HTTPException(404, "Provider not found")
    return rows[0]


@app.get("/batteries")
def batteries(q: SearchQuery = "", provider_id: UUID | None = None, unassigned: bool = False,
              limit: PageLimit = 25, offset: PageOffset = 0):
    rows = list_batteries(q, limit + 1, offset, provider_id=provider_id, unassigned=unassigned)
    return {"batteries": rows[:limit], "has_more": len(rows) > limit}


@app.get("/batteries/{battery_id}")
def battery_detail(battery_id: UUID):
    rows = list_batteries("", 1, 0, battery_id=battery_id)
    if not rows:
        raise HTTPException(404, "Battery not found")
    return rows[0]


@app.get("/runs")
def runs(q: SearchQuery = "", battery_id: UUID | None = None,
         limit: PageLimit = 25, offset: PageOffset = 0):
    """Measurement runs ordered by latest activity, including runs without closing files."""
    rows = list_runs(q, limit + 1, offset, battery_id=battery_id)
    return {"runs": rows[:limit], "has_more": len(rows) > limit,
            "inactivity_minutes": RUN_INACTIVITY_MINUTES}


class RunEdit(BaseModel):
    action: Literal["split", "merge", "reset"]
    target_id: UUID
    version: str = Field(min_length=1, max_length=128)


@app.get("/runs/{run_id}/editor")
def run_editor(run_id: UUID, limit: PageLimit = 20, offset: PageOffset = 0):
    """Review chronological measurements, corrections and eligible neighboring runs."""
    return run_edits.editor(run_id, limit, offset)


@app.post("/runs/{run_id}/edits")
def edit_run(run_id: UUID, edit: RunEdit):
    """Split before a measurement, merge an adjacent run or reset a measurement's rule."""
    return run_edits.apply_edit(run_id, edit.action, edit.target_id, edit.version)


def validate_voltage_range(field, gt, lt, gte, lte):
    if any(v is not None and not math.isfinite(v) for v in (gt, lt, gte, lte)):
        raise HTTPException(422, f"{field} limits must be finite numbers in volts")
    if (gt is not None and gte is not None) or (lt is not None and lte is not None):
        raise HTTPException(422, f"Use only one lower and one upper limit for {field}")
    lower = gt if gt is not None else gte
    upper = lt if lt is not None else lte
    if lower is not None and upper is not None:
        if lower > upper or (lower == upper and (gt is not None or lt is not None)):
            raise HTTPException(422, f"{field} limits must define a nonempty range")


@app.get("/tests")
def list_tests(
    q: SearchQuery = "",
    measured_from: datetime | None = None,
    measured_before: datetime | None = None,
    limit: PageLimit = 25,
    offset: PageOffset = 0,
    battery_id: UUID | None = None,
    provider_id: UUID | None = None,
    run_id: UUID | None = None,
    kind: Literal["measurement", "run_end"] | None = None,
    saturated: bool | None = None,
    start_voltage_gt: float | None = None,
    start_voltage_lt: float | None = None,
    end_voltage_gt: float | None = None,
    end_voltage_lt: float | None = None,
    start_voltage_gte: float | None = None,
    start_voltage_lte: float | None = None,
    end_voltage_gte: float | None = None,
    end_voltage_lte: float | None = None,
    comparison_only: bool = False,
    after_id: UUID | None = None,
):
    """Measurement voltages in V. Use gte/lte for inclusive limits and gt/lt for strict ones.

    Set comparison_only for MAT measurement labels in ascending pair_id order.
    While has_more is true, pass the last pair_id as after_id to fetch the next group.
    """
    if after_id is not None and (not comparison_only or offset):
        raise HTTPException(422, "after_id requires comparison_only=true and offset=0")
    validate_measurement_range(measured_from, measured_before)
    validate_voltage_range("start_voltage", start_voltage_gt, start_voltage_lt, start_voltage_gte, start_voltage_lte)
    validate_voltage_range("end_voltage", end_voltage_gt, end_voltage_lt, end_voltage_gte, end_voltage_lte)
    rows = search_tests(q, measured_from, measured_before, limit + 1, offset,
                        battery_id=battery_id, provider_id=provider_id, run_id=run_id,
                        kind=kind, saturated=saturated,
                        start_voltage_gt=start_voltage_gt, start_voltage_lt=start_voltage_lt,
                        end_voltage_gt=end_voltage_gt, end_voltage_lt=end_voltage_lt,
                        start_voltage_gte=start_voltage_gte, start_voltage_lte=start_voltage_lte,
                        end_voltage_gte=end_voltage_gte, end_voltage_lte=end_voltage_lte,
                        comparison_only=comparison_only, after_id=after_id)
    return {"tests": rows[:limit], "has_more": len(rows) > limit}


def require_test(pair_id):
    record = find_test(pair_id)
    if record is None:
        raise HTTPException(404, "Test not found")
    return record


def stored_file(value):
    path = Path(value).resolve()
    if not path.is_relative_to(UPLOAD_DIR.resolve()) or not path.is_file():
        raise HTTPException(404, "File unavailable")
    return path


@app.get("/tests/{pair_id}")
def test_detail(pair_id: UUID):
    record = require_test(pair_id)
    metadata_path = record.pop("metadata_path")
    data_path = record.pop("data_path")
    if record["header"] is None:
        # Legacy pairs predate the JSONB snapshot.
        try:
            record["header"] = json.loads(stored_file(metadata_path).read_bytes())
        except (HTTPException, OSError, ValueError):
            record["header"] = None
    record["header_filename"] = record["header_filename"] or Path(metadata_path).name
    record["data_filename"] = record["data_filename"] or Path(data_path).name
    return record


# The isolated worker has one parser. Bound waiting readers before opening a DB connection.
_SPECTRUM_JOBS = BoundedSemaphore(2)


@contextmanager
def spectrum_job():
    if not _SPECTRUM_JOBS.acquire(blocking=False):
        raise HTTPException(429, "Spectrum reader is busy. Please retry.", headers={"Retry-After": "2"})
    try:
        yield
    finally:
        _SPECTRUM_JOBS.release()


def read_spectrum_file(pair_id, record):
    if record is None:
        raise HTTPException(404, "Test not found")
    if record["record_kind"] == "run_end":
        raise HTTPException(422, "This final state has no impedance spectrum.")
    try:
        path = stored_file(record["data_path"])
        if not (record["data_filename"] or path.name).lower().endswith(".mat"):
            raise HTTPException(422, "An impedance diagram requires a MAT file.")
        data = spectrum_cache.get_spectrum(pair_id, path)
        if data is not None:
            return data
        with path.open("rb") as stream:
            data = read_impedance(stream)
        spectrum_cache.put_spectrum(pair_id, path, data)
        return data
    except MatWorkerError as exc:
        raise HTTPException(503, "MAT reader unavailable or timed out. Please retry.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(404, "File unavailable") from exc


@app.get("/tests/{pair_id}/impedance")
def impedance(pair_id: UUID):
    """Return original signed Z values in ohms. The chart plots -Im(Z)."""
    with spectrum_job():
        return read_spectrum_file(pair_id, find_spectrum_files([pair_id]).get(str(pair_id)))


@app.get("/spectra")
async def spectra(request: Request, pair_id: Annotated[list[UUID], Query(min_length=1, max_length=8)]):
    """Read one bounded batch in request order. Keep individual file errors alongside valid data."""
    with spectrum_job():
        ids = [str(key) for key in pair_id]
        records = await run_in_threadpool(find_spectrum_files, ids)
        results = {}
        for key in dict.fromkeys(ids):
            if await request.is_disconnected():
                raise HTTPException(499, "Client closed request")
            try:
                data = await run_in_threadpool(read_spectrum_file, key, records.get(key))
                results[key] = {"pair_id": key, "data": data}
            except HTTPException as exc:
                if exc.status_code not in (404, 422):
                    raise
                results[key] = {"pair_id": key, "error": exc.detail}
        # A response can contain 80,000 samples. Keep JSON encoding off the event loop.
        return await run_in_threadpool(JSONResponse, {"spectra": [results[key] for key in ids]})


@app.get("/tests/{pair_id}/files/{kind}")
def download(pair_id: UUID, kind: Literal["header", "data"]):
    record = require_test(pair_id)
    path = stored_file(record["metadata_path" if kind == "header" else "data_path"])
    return FileResponse(path, filename=record[f"{kind}_filename"] or path.name,
                        media_type="application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff"})
