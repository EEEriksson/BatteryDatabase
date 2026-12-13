import asyncio
import json
import os
import re
import shutil
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path

import psycopg2
from fastapi import FastAPI, File, HTTPException, UploadFile

from app.database import (
    get_db_connection,
    get_or_create_cell,
    get_or_create_instrument,
    get_tests_by_instrument,
    get_tests_by_user,
    save_pair_to_db,
)

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads"))
MEASUREMENT_TIME_MIGRATION = (
    Path(__file__).resolve().parents[1] / "db" / "migrations" / "001_add_measured_at.sql"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    migration = MEASUREMENT_TIME_MIGRATION.read_text(encoding="utf-8")
    for attempt in range(5):
        try:
            with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
                cur.execute(migration)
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

    user_id = metadata.get("user_id")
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
    try:
        measured_at = datetime.fromisoformat(measurement_time.strip())
        if measured_at.utcoffset() is None:
            raise ValueError("Missing UTC offset")
    except (AttributeError, ValueError) as exc:
        raise HTTPException(400, "Measurement time must be ISO 8601 with a UTC offset") from exc

    instrument_id = get_or_create_instrument(instrument_name)
    cell_name = metadata.get("cell_name")
    cell_id = get_or_create_cell(cell_name) if cell_name else None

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

        save_pair_to_db(
            user_id,
            instrument_id,
            experiment_name,
            str(metadata_path),
            str(data_path),
            cell_id,
            measured_at=measured_at,
        )
    except Exception as exc:
        for path in created_paths:
            path.unlink(missing_ok=True)
        if isinstance(exc, FileExistsError):
            raise HTTPException(409, "An upload already uses this measurement filename") from exc
        raise

    return {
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
