import os
from contextlib import closing
from datetime import datetime
import psycopg2
from dotenv import load_dotenv

load_dotenv()

def get_db_connection():
    return psycopg2.connect(
        host=os.getenv("DB_HOST", "db"), # "db" is the service name in docker-compose
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASS"),
        port=os.getenv("DB_PORT", "5432")
    )


def save_pair_to_db(
    user_id: str | None,
    instrument_id: str,
    experiment_name: str,
    metadata_path: str,
    data_path: str,
    cell_id: str | None = None,
    *,
    measured_at: datetime | None = None,
    header_json: str,
    header_filename: str,
    data_filename: str,
):
    conn = get_db_connection()
    cur = conn.cursor()
    
    query = """
        INSERT INTO file_pairs (
            user_id, instrument_id, experiment_name, metadata_path, data_path, cell_id, measured_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING pair_id;
    """
    
    try:
        cur.execute(query, (user_id, instrument_id, experiment_name, metadata_path, data_path, cell_id, measured_at))
        pair_id = cur.fetchone()[0]
        cur.execute("""
            INSERT INTO test_headers (pair_id, header, header_filename, data_filename)
            VALUES (%s, %s::jsonb, %s, %s)
        """, (pair_id, header_json, header_filename, data_filename))
        conn.commit()
        return pair_id
    except Exception as e:
        conn.rollback()  # Rollback changes if anything crashes (e.g., invalid user_id UUID)
        raise e
    finally:
        cur.close()
        conn.close()

def get_or_create_instrument(model_name: str):
    conn = get_db_connection()
    cur = conn.cursor()
    
    try:
        # 1. Check if it already exists
        cur.execute("SELECT instrument_id FROM instruments WHERE model_name = %s;", (model_name,))
        row = cur.fetchone()
        
        if row:
            return row[0]  # Return early if found
            
        # 2. Insert if it doesn't exist
        query = """
            INSERT INTO instruments (model_name)
            VALUES (%s)
            ON CONFLICT (model_name) DO NOTHING
            RETURNING instrument_id;
        """
        cur.execute(query, (model_name,))
        result = cur.fetchone()
        
        # Concurrency fallback if another thread inserted it at the same time
        if not result:
            cur.execute("SELECT instrument_id FROM instruments WHERE model_name = %s;", (model_name,))
            result = cur.fetchone()
            
        conn.commit()
        return result[0]
        
    except Exception as e:
        conn.rollback()  # Roll back changes safely if it crashes
        raise e
        
    finally:
        # This ALWAYS runs, ensuring we don't leak database connections
        cur.close()
        conn.close()

def get_or_create_cell(cell_name: str):
    conn = get_db_connection()
    cur = conn.cursor()
    
    try:
        # 1. Check if it already exists
        cur.execute("SELECT cell_id FROM cells WHERE cell_name = %s;", (cell_name,))
        row = cur.fetchone()
        
        if row:
            return row[0]  # Return early if found
            
        # 2. Insert if it doesn't exist
        query = """
            INSERT INTO cells (cell_name)
            VALUES (%s)
            ON CONFLICT (cell_name) DO NOTHING
            RETURNING cell_id;
        """
        cur.execute(query, (cell_name,))
        result = cur.fetchone()
        
        # Concurrency fallback if another thread inserted it at the same time
        if not result:
            cur.execute("SELECT cell_id FROM cells WHERE cell_name = %s;", (cell_name,))
            result = cur.fetchone()
            
        conn.commit()
        return result[0]
        
    except Exception as e:
        conn.rollback()  # Roll back changes safely if it crashes
        raise e
        
    finally:
        # This ALWAYS runs, ensuring we don't leak database connections
        cur.close()
        conn.close()

def get_tests_by_instrument(model_name: str, measured_from=None, measured_before=None):
    conn = get_db_connection()
    cur = conn.cursor()
    
    # We use an INNER JOIN to fetch the data along with the instrument info
    query = """
        SELECT fp.pair_id, fp.experiment_name, fp.metadata_path, fp.data_path,
               fp.created_at, fp.measured_at, i.model_name
        FROM file_pairs fp
        JOIN instruments i ON fp.instrument_id = i.instrument_id
        WHERE i.model_name = %s
          AND (%s::timestamptz IS NULL OR fp.measured_at >= %s)
          AND (%s::timestamptz IS NULL OR fp.measured_at < %s)
        ORDER BY fp.created_at DESC;
    """
    try:
        cur.execute(query, (model_name, measured_from, measured_from, measured_before, measured_before))
        columns = [desc[0] for desc in cur.description]
        # Convert rows into a list of dictionaries so FastAPI can easily serve it as clean JSON
        results = [dict(zip(columns, row)) for row in cur.fetchall()]
        return results
    finally:
        cur.close()
        conn.close()

def get_tests_by_user(username: str, measured_from=None, measured_before=None):
    conn = get_db_connection()
    cur = conn.cursor()
    
    query = """
        SELECT fp.pair_id, fp.experiment_name, fp.metadata_path, fp.data_path,
               fp.created_at, fp.measured_at, u.username
        FROM file_pairs fp
        JOIN users u ON fp.user_id = u.user_id
        WHERE u.username = %s
          AND (%s::timestamptz IS NULL OR fp.measured_at >= %s)
          AND (%s::timestamptz IS NULL OR fp.measured_at < %s)
        ORDER BY fp.created_at DESC;
    """
    try:
        cur.execute(query, (username, measured_from, measured_from, measured_before, measured_before))
        columns = [desc[0] for desc in cur.description]
        results = [dict(zip(columns, row)) for row in cur.fetchall()]
        return results
    finally:
        cur.close()
        conn.close()


_CATALOG = """
    SELECT fp.pair_id, fp.experiment_name, fp.measured_at, fp.created_at,
           u.username, i.model_name AS instrument_name, c.cell_name,
           e.schema_version, e.tester_id, e.serial_number, e.location,
           e.firmware_version, e.last_calibration_date, e.device_id,
           e.batch, e.device_serial_number,
           d.manufacturer, d.device_model, d.family, d.file_name, d.timezone,
           d.channel_number, d.operator_name, d.test_type, d.procedure_name,
           d.description, d.project, d.comment, d.spacing_type,
           d.lin_separation, d.log_separation, d.log_unit,
           e.attributes->'Device Chemistry Common Name'->>'value' AS chemistry,
           e.attributes->'Nominal Capacity' AS capacity,
           e.attributes->'Project Code'->>'value' AS project_code
    {extra}
    FROM file_pairs fp
    LEFT JOIN users u USING (user_id)
    LEFT JOIN instruments i USING (instrument_id)
    LEFT JOIN cells c USING (cell_id)
    LEFT JOIN test_equipment e USING (pair_id)
    LEFT JOIN test_details d USING (pair_id)
"""


def _rows(sql, params):
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        columns = [field[0] for field in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def search_tests(q, measured_from, measured_before, limit, offset):
    predicates, params = [], []
    if q.strip():
        predicates.append("""strpos(lower(concat_ws(' ', fp.experiment_name,
            c.cell_name, i.model_name, u.username, fp.pair_id, e.tester_id,
            e.serial_number, e.location, e.firmware_version, e.attributes::text,
            e.batch, e.device_serial_number, d.manufacturer, d.device_model,
            d.family, d.file_name, d.operator_name,
            d.test_type, d.procedure_name, d.description, d.project, d.comment)), lower(%s)) > 0""")
        params.append(q.strip())
    if measured_from:
        predicates.append("fp.measured_at >= %s")
        params.append(measured_from)
    if measured_before:
        predicates.append("fp.measured_at < %s")
        params.append(measured_before)
    sql = _CATALOG.format(extra="")
    if predicates:
        sql += " WHERE " + " AND ".join(predicates)
    sql += " ORDER BY fp.measured_at DESC NULLS LAST, fp.pair_id LIMIT %s OFFSET %s"
    return _rows(sql, params + [limit, offset])


def find_test(pair_id):
    sql = _CATALOG.format(extra=""", fp.metadata_path, fp.data_path, h.header,
        h.header_filename, h.data_filename""")
    rows = _rows(sql + " LEFT JOIN test_headers h USING (pair_id) WHERE fp.pair_id = %s",
                 (str(pair_id),))
    return rows[0] if rows else None
