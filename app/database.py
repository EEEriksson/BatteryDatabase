import os
from contextlib import closing
from datetime import datetime
import psycopg2
from dotenv import load_dotenv

from app.search import search_condition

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
    is_run_end: bool = False,
):
    conn = get_db_connection()
    cur = conn.cursor()
    
    query = """
        INSERT INTO file_pairs (
            user_id, instrument_id, experiment_name, metadata_path, data_path, cell_id, measured_at, is_run_end
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING pair_id;
    """
    
    try:
        cur.execute(query, (user_id, instrument_id, experiment_name, metadata_path, data_path,
                            cell_id, measured_at, is_run_end))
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
          AND NOT fp.is_run_end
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
          AND NOT fp.is_run_end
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


_CAN_PLOT = """(NOT fp.is_run_end AND
    lower(right(coalesce(nullif(h.data_filename, ''), fp.data_path), 4)) = '.mat')"""

_TEST_TABLES = """
    FROM file_pairs fp
    LEFT JOIN cells c USING (cell_id)
    LEFT JOIN batteries b USING (battery_id)
    LEFT JOIN test_headers h USING (pair_id)
"""
_TEST_DETAILS = """
    LEFT JOIN test_equipment e USING (pair_id)
    LEFT JOIN test_details d USING (pair_id)
"""
_TEST_NAMES = """
    LEFT JOIN users u USING (user_id)
    LEFT JOIN instruments i USING (instrument_id)
    LEFT JOIN battery_providers p USING (provider_id)
"""
_TEST_RUNS = """
    LEFT JOIN run_events member ON member.pair_id = fp.pair_id
    LEFT JOIN run_events r ON r.pair_id = member.run_id
"""

_COMPARISON = """
    SELECT fp.pair_id, fp.experiment_name, b.device_label, c.cell_name,
           h.header->'instrument'->>'tester_id' AS tester_id, fp.measured_at
""" + _TEST_TABLES

_CATALOG = f"""
    SELECT fp.pair_id, fp.experiment_name, fp.measured_at, fp.created_at,
           u.username, i.model_name AS instrument_name, c.cell_name,
           e.schema_version, e.tester_id, e.serial_number, e.location,
           e.firmware_version, e.last_calibration_date, e.device_id,
           e.batch, e.device_serial_number, e.device_serial_number AS internal_serial,
           e.production_date, e.age_description,
           e.age_cycles, e.age_unit, e.device_project, e.customer, e.saturated, e.end_voltage,
           CASE WHEN NOT fp.is_run_end THEN h.start_voltage_v::float8 END AS start_voltage_v,
           CASE WHEN NOT fp.is_run_end THEN h.end_voltage_v::float8 END AS end_voltage_v,
           {_CAN_PLOT} AS can_plot,
           fp.battery_id, b.device_label, b.provider_id, p.name AS provider_name,
           CASE WHEN fp.is_run_end THEN 'run_end' ELSE 'measurement' END AS record_kind,
           member.run_id, run_status(r) AS run_status,
           CASE WHEN r.is_run_end THEN r.measured_at END AS run_ended_at,
           d.manufacturer, d.device_model, d.family, d.file_name, d.timezone,
           d.channel_number, d.operator_name, d.test_type, d.procedure_name,
           d.description, d.project, d.comment, d.spacing_type,
           d.lin_separation, d.log_separation, d.log_unit,
           e.attributes->'Device Chemistry Common Name'->>'value' AS chemistry,
           e.attributes->'Nominal Capacity' AS capacity, e.device_project AS project_code
    {{extra}}
""" + _TEST_TABLES + _TEST_DETAILS + _TEST_NAMES + _TEST_RUNS


def _rows(sql, params):
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        columns = [field[0] for field in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


_TEST_FIELDS = {
    "battery": "concat_ws(' ', b.device_label, c.cell_name, e.device_id)",
    "provider": "coalesce(p.name, 'Unknown provider')", "manufacturer": "d.manufacturer",
    "family": "d.family", "batch": "e.batch", "serial": "e.device_serial_number",
    "model": "d.device_model", "chemistry": "e.attributes->'Device Chemistry Common Name'->>'value'",
    "age": "e.age_description", "cycles": "e.age_cycles", "customer": "e.customer",
    "device_project": "e.device_project", "project": "d.project",
    "instrument": "concat_ws(' ', i.model_name, e.tester_id, e.serial_number)",
    "tester": "e.tester_id", "operator": "d.operator_name", "location": "e.location",
    "channel": "d.channel_number", "type": "d.test_type", "test_type": "d.test_type",
    "procedure": "d.procedure_name", "saturated": "e.saturated",
    "description": "d.description", "comment": "d.comment",
    "file": "concat_ws(' ', d.file_name, h.data_filename, h.header_filename)",
    "kind": "CASE WHEN fp.is_run_end THEN 'run_end' ELSE 'measurement' END",
    "any": """concat_ws(' ', fp.experiment_name, c.cell_name, b.device_label, p.name,
        h.data_filename, h.header_filename, i.model_name, u.username, fp.pair_id,
        e.tester_id, e.serial_number, e.location, e.firmware_version, e.attributes::text,
        e.batch, e.device_serial_number, e.age_description, e.device_project, e.customer,
        d.manufacturer, d.device_model, d.family, d.file_name, d.operator_name,
        d.test_type, d.procedure_name, d.description, d.project, d.comment,
        CASE WHEN fp.is_run_end THEN 'Run end' END)""",
}


def search_tests(q, measured_from, measured_before, limit, offset, *,
                 battery_id=None, provider_id=None, run_id=None, kind=None, saturated=None,
                 start_voltage_gt=None, start_voltage_lt=None, end_voltage_gt=None, end_voltage_lt=None,
                 start_voltage_gte=None, start_voltage_lte=None, end_voltage_gte=None, end_voltage_lte=None,
                 comparison_only=False, after_id=None):
    predicates, params = [], []
    if q.strip():
        condition, terms = search_condition(q, _TEST_FIELDS)
        predicates.append(condition)
        params.extend(terms)
    voltages = (
        ("h.start_voltage_v > %s", start_voltage_gt),
        ("h.start_voltage_v < %s", start_voltage_lt),
        ("h.start_voltage_v >= %s", start_voltage_gte),
        ("h.start_voltage_v <= %s", start_voltage_lte),
        ("h.end_voltage_v > %s", end_voltage_gt),
        ("h.end_voltage_v < %s", end_voltage_lt),
        ("h.end_voltage_v >= %s", end_voltage_gte),
        ("h.end_voltage_v <= %s", end_voltage_lte),
    )
    for condition, value in (
        ("fp.measured_at >= %s", measured_from),
        ("fp.measured_at < %s", measured_before),
        ("fp.battery_id = %s", str(battery_id) if battery_id else None),
        ("b.provider_id = %s", str(provider_id) if provider_id else None),
        # A previous bookmark can refer to any member, including before a late
        # upload or an explicit end marker changed the canonical ID.
        ("member.run_id = (SELECT run_id FROM run_events WHERE pair_id = %s)", str(run_id) if run_id else None),
        ("e.saturated = %s", saturated),
        *voltages,
    ):
        if value is not None:
            predicates.append(condition)
            params.append(value)
    if kind:
        predicates.append("fp.is_run_end = %s")
        params.append(kind == "run_end")
    if comparison_only:
        # Walk the primary key for selection without fetching complete records.
        sql = _COMPARISON
        if q.strip() or saturated is not None:
            sql += _TEST_DETAILS
        if q.strip():
            sql += _TEST_NAMES
        if run_id:
            sql += " JOIN run_events member ON member.pair_id = fp.pair_id"
        predicates.append(_CAN_PLOT)
        if after_id is not None:
            predicates.append("fp.pair_id > %s")
            params.append(str(after_id))
        order = "fp.pair_id"
    else:
        sql = _CATALOG.format(extra="")
        # A run ending's end_voltage is the final OCV, not a test's end voltage.
        if any(value is not None for _, value in voltages):
            predicates.append("NOT fp.is_run_end")
        order = "fp.measured_at DESC NULLS LAST, fp.pair_id"
    if predicates:
        sql += " WHERE " + " AND ".join(predicates)
    sql += " ORDER BY " + order + " LIMIT %s OFFSET %s"
    return _rows(sql, params + [limit, offset])


def find_test(pair_id):
    sql = _CATALOG.format(extra=""", fp.metadata_path, fp.data_path, h.header,
        h.header_filename, h.data_filename, ending.end_voltage AS run_end_voltage""")
    rows = _rows(sql + """
        LEFT JOIN test_equipment ending ON r.is_run_end AND ending.pair_id = r.run_id
        WHERE fp.pair_id = %s
    """, (str(pair_id),))
    return rows[0] if rows else None


_RUN_FIELDS = {
    "battery": "b.device_label", "provider": "coalesce(p.name, 'Unknown provider')",
    "instrument": "concat_ws(' ', i.model_name, r.tester_id)", "tester": "r.tester_id",
    "channel": "r.channel_number", "status": "r.status",
    "any": """concat_ws(' ', b.device_label, p.name, i.model_name, r.tester_id,
                        r.channel_number, r.status, r.run_id)""",
}


def list_runs(q, limit, offset, *, battery_id=None):
    conditions, params = ["r.measurement_count > 0"], []
    if q.strip():
        condition, terms = search_condition(q, _RUN_FIELDS)
        conditions.append(condition)
        params.extend(terms)
    if battery_id:
        conditions.append("r.battery_id = %s")
        params.append(str(battery_id))
    # Look up plottable attachment counts only for the requested page.
    sql = f"""
        SELECT page.*, (
            SELECT count(*) FROM run_corrections c JOIN run_events m USING (pair_id)
            WHERE m.run_id = page.run_id
        ) AS correction_count, (
            SELECT count(*) FROM run_events m
            JOIN file_pairs fp USING (pair_id)
            JOIN test_headers h USING (pair_id)
            WHERE m.run_id = page.run_id AND {_CAN_PLOT}
        ) AS plottable_count
        FROM (
            SELECT r.run_id, r.battery_id, b.device_label, p.name AS provider_name,
                   i.model_name AS instrument_name, r.tester_id, r.channel_number,
                   r.started_at, r.last_measured_at, r.finished_at, r.run_ended_at,
                   r.measurement_count, r.status
            FROM test_runs r JOIN batteries b USING (battery_id)
            JOIN instruments i USING (instrument_id)
            LEFT JOIN battery_providers p USING (provider_id)
            WHERE {" AND ".join(conditions)}
            ORDER BY r.last_measured_at DESC, r.run_id
            LIMIT %s OFFSET %s
        ) page
        ORDER BY page.last_measured_at DESC, page.run_id
    """
    return _rows(sql, params + [limit, offset])


_BATTERY_FIELDS = {
    "any": """concat_ws(' ', device_label, coalesce(provider_name, 'Unknown provider'),
                        manufacturer, family, model, batch, internal_serial)""",
    "battery": "device_label", "provider": "coalesce(provider_name, 'Unknown provider')",
    "manufacturer": "manufacturer",
    "family": "family", "model": "model", "batch": "batch", "serial": "internal_serial",
}


def list_batteries(q, limit, offset, *, provider_id=None, unassigned=False, battery_id=None):
    conditions, params = [], []
    if q.strip():
        condition, terms = search_condition(q, _BATTERY_FIELDS)
        conditions.append(condition)
        params.extend(terms)
    if provider_id:
        conditions.append("provider_id = %s")
        params.append(str(provider_id))
    if unassigned:
        conditions.append("provider_id IS NULL")
    if battery_id:
        conditions.append("battery_id = %s")
        params.append(str(battery_id))
    sql = "SELECT * FROM battery_catalog"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY lower(device_label), batch, battery_id LIMIT %s OFFSET %s"
    return _rows(sql, params + [limit, offset])


def list_providers(q, limit, offset, *, provider_id=None):
    sql = """
        SELECT provider_id, provider_name, count(*) AS battery_count,
               sum(measurement_count) AS measurement_count, sum(run_end_count) AS run_end_count,
               array_agg(DISTINCT family ORDER BY family) FILTER (WHERE family IS NOT NULL) AS families,
               max(last_seen) AS last_seen
        FROM battery_catalog
    """
    params = []
    if provider_id:
        sql += " WHERE provider_id = %s"
        params.append(str(provider_id))
    elif q.strip():
        name = "coalesce(provider_name, 'Unknown provider')"
        condition, params = search_condition(q, {"any": name, "provider": name})
        sql += " WHERE " + condition
    sql += " GROUP BY provider_id, provider_name ORDER BY lower(provider_name), provider_id LIMIT %s OFFSET %s"
    return _rows(sql, params + [limit, offset])


def find_spectrum_files(pair_ids):
    """Fetch only the fields needed for MAT reads, closing the connection before parsing."""
    rows = _rows("""
        SELECT fp.pair_id, fp.data_path, h.data_filename,
               CASE WHEN fp.is_run_end THEN 'run_end' ELSE 'measurement' END AS record_kind
        FROM file_pairs fp
        LEFT JOIN test_headers h USING (pair_id)
        WHERE fp.pair_id = ANY(%s::uuid[])
    """, ([str(pair_id) for pair_id in pair_ids],))
    return {str(row["pair_id"]): row for row in rows}
