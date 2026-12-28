import asyncio
from typing import Annotated, Literal
from uuid import UUID, uuid4
from fastapi import Query
from fastapi.responses import FileResponse
import json
import logging
import os
import re
import shutil
from contextlib import asynccontextmanager, closing
from datetime import date, datetime
from pathlib import Path
from io import BytesIO

import psycopg2
from fastapi import FastAPI, File, Form, HTTPException, UploadFile

from app.mat_header import mat_header
from app.database import (
    get_db_connection, search_tests, find_test,
    get_or_create_cell,
    get_or_create_instrument,
    get_tests_by_instrument,
    get_tests_by_user,
    save_pair_to_db,
)

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads"))
MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"


@asynccontextmanager
async def lifespan(app: FastAPI):
    migrations = sorted(MIGRATIONS.glob('*.sql'))
    for attempt in range(5):
        try:
            with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
                for migration in migrations:
                    cur.execute(migration.read_text(encoding="utf-8"))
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


def validate_nested_test(device, test):
    for obj, prefix, keys in (
        (device, "device", ("manufacturer", "model", "family")),
        (test, "test", ("file_name", "timezone", "location", "operator", "test_type",
                        "procedure_name", "description", "project", "comment")),
    ):
        for key in keys:
            if key in obj and not isinstance(obj[key], str):
                raise HTTPException(400, f"{prefix}.{key} must be text")
    channel = test.get("channel_number", 0)
    if type(channel) is not int or not -(2**31) <= channel < 2**31:
        raise HTTPException(400, "test.channel_number must be a 32-bit integer")

    for section in ("test_conditions", "signal_parameters"):
        items = test.get(section, {})
        if not isinstance(items, dict):
            raise HTTPException(400, f"test.{section} must be an object")
        for key, item in items.items():
            path = f"test.{section}.{key}"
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


@app.post("/upload-mat")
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
):
    """Repeat data_file to upload a batch. Optional fields fill missing test details."""
    defaults = {
        "location": location, "operator": operator, "procedure_name": procedure_name,
        "description": description, "project": project, "comment": comment,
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
    filename = original_name(data_file, "")
    try:
        header = mat_header(filename, data_file.file, defaults)
        content = json.dumps(header, indent=2, allow_nan=False).encode("utf-8")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with BytesIO(content) as stream:
        metadata = UploadFile(stream, filename=filename[:-4] + ".json")
        return upload_file_pair(metadata, data_file)


@app.post("/upload-pair")
def upload_file_pair(
    metadata_file: UploadFile = File(...),
    data_file: UploadFile = File(...),
):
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
        cell_name = device.get("device_id")
        for field, value in (("instrument.model", instrument_name),
                             ("device.device_id", cell_name)):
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
        attrs = device.get("attributes", {})
        if not isinstance(attrs, dict):
            raise HTTPException(400, "Expected a device.attributes object")
        for key, item in attrs.items():
            if (not isinstance(item, dict) or "value" not in item
                    or not isinstance(item.get("unit", ""), str)):
                raise HTTPException(400, f"Invalid device attribute: {key}")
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
        target_dir = UPLOAD_DIR / "pairs"
        target_dir.mkdir(parents=True, exist_ok=True)
        token = uuid4().hex
        metadata_path = target_dir / f"{token}_header.json"
        data_path = target_dir / f"{token}_data.bin"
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


@app.get("/tests")
def list_tests(
    q: str = Query("", max_length=200),
    measured_from: datetime | None = None,
    measured_before: datetime | None = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    validate_measurement_range(measured_from, measured_before)
    rows = search_tests(q, measured_from, measured_before, limit + 1, offset)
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


@app.get("/tests/{pair_id}/files/{kind}")
def download(pair_id: UUID, kind: Literal["header", "data"]):
    record = require_test(pair_id)
    path = stored_file(record["metadata_path" if kind == "header" else "data_path"])
    return FileResponse(path, filename=record[f"{kind}_filename"] or path.name,
                        media_type="application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff"})
