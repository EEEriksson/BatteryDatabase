-- A small chronological index keeps ordinary uploads and run lookups local.
-- Do not infer identity from a model name or the shared MCC filename segment.
CREATE TABLE IF NOT EXISTS run_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    inactivity_minutes integer NOT NULL CHECK (inactivity_minutes BETWEEN 1 AND 525600)
);
INSERT INTO run_settings (inactivity_minutes) VALUES (10) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS run_events (
    pair_id uuid PRIMARY KEY REFERENCES test_headers ON DELETE CASCADE,
    stream text NOT NULL,
    battery_id uuid NOT NULL,
    measured_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    is_run_end boolean NOT NULL,
    run_id uuid NOT NULL
);
CREATE INDEX IF NOT EXISTS run_event_order ON run_events (stream, measured_at, is_run_end, pair_id);
CREATE INDEX IF NOT EXISTS run_event_members ON run_events (run_id, pair_id);
CREATE INDEX IF NOT EXISTS battery_run_members ON run_events (battery_id, run_id);

-- Unknown durations contribute no extra time. Bound untrusted numeric values
-- before timestamp arithmetic. Direct MAT uploads use seconds.
CREATE OR REPLACE FUNCTION measurement_duration(item jsonb)
RETURNS interval LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    scale numeric;
    seconds numeric;
BEGIN
    IF jsonb_typeof(item->'value') = 'number' THEN
        scale := CASE lower(btrim(item->>'unit'))
            WHEN 'ms' THEN 0.001 WHEN 's' THEN 1 WHEN 'sec' THEN 1
            WHEN 'min' THEN 60 WHEN 'h' THEN 3600 END;
        seconds := (item->>'value')::numeric;
        IF scale IS NOT NULL AND seconds BETWEEN 0 AND 31536000 / scale THEN
            RETURN make_interval(secs => (seconds * scale)::float8);
        END IF;
    END IF;
    RETURN interval '0';
END;
$$;

CREATE OR REPLACE VIEW run_event_source AS
SELECT fp.pair_id, jsonb_build_array(fp.instrument_id, btrim(e.tester_id), d.channel_number)::text AS stream,
       fp.battery_id, fp.measured_at,
       CASE WHEN fp.is_run_end THEN fp.measured_at ELSE
            fp.measured_at + measurement_duration(h.header#>'{test,signal_parameters,duration}')
       END AS finished_at, fp.is_run_end
FROM file_pairs fp
JOIN test_headers h USING (pair_id)
JOIN test_equipment e USING (pair_id)
JOIN test_details d USING (pair_id)
WHERE fp.measured_at IS NOT NULL AND fp.battery_id IS NOT NULL AND fp.instrument_id IS NOT NULL
  AND octet_length(btrim(e.tester_id)) BETWEEN 1 AND 512;

-- A delayed final state can close the most recent run on the channel.
-- It cannot bridge earlier idle gaps, a previous ending or a battery change.
CREATE OR REPLACE FUNCTION continues_run(prior run_events, current_event run_events, idle interval)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT NOT prior.is_run_end AND prior.battery_id = current_event.battery_id
       AND (current_event.is_run_end OR current_event.measured_at <= prior.finished_at + idle)
$$;

-- Sorting is needed only for a backfill, a threshold change or the groups
-- immediately adjacent to an out-of-order change. Equal times put markers last.
CREATE OR REPLACE FUNCTION regroup_runs(affected uuid[] DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    WITH boundaries AS (
        SELECT e.*, CASE WHEN continues_run(lag(e) OVER w, e, make_interval(mins => inactivity_minutes))
                         THEN 0 ELSE 1 END AS starts
        FROM run_events e CROSS JOIN run_settings
        WHERE affected IS NULL OR e.run_id = ANY(affected)
        WINDOW w AS (PARTITION BY stream ORDER BY measured_at, is_run_end, pair_id)
    ), numbered AS (
        SELECT *, sum(starts) OVER (PARTITION BY stream ORDER BY measured_at, is_run_end, pair_id) AS n
        FROM boundaries
    ), assigned AS (
        SELECT pair_id, first_value(pair_id) OVER (
            PARTITION BY stream, n ORDER BY is_run_end DESC, measured_at, pair_id
        ) AS id
        FROM numbered
    )
    UPDATE run_events e SET run_id = a.id FROM assigned a
    WHERE e.pair_id = a.pair_id AND e.run_id <> a.id;
END;
$$;

CREATE OR REPLACE FUNCTION update_run_neighbors()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    event run_events;
    prior run_events;
    following uuid;
    idle interval;
BEGIN
    IF TG_OP = 'DELETE' THEN event := OLD; ELSE event := NEW; END IF;
    -- Serialize concurrent uploads to the same instrument channel until commit.
    PERFORM pg_advisory_xact_lock(hashtextextended(event.stream, 51));
    SELECT * INTO prior FROM run_events WHERE stream = event.stream
      AND (measured_at, is_run_end, pair_id) < (event.measured_at, event.is_run_end, event.pair_id)
      ORDER BY measured_at DESC, is_run_end DESC, pair_id DESC LIMIT 1;
    SELECT run_id INTO following FROM run_events WHERE stream = event.stream
      AND (measured_at, is_run_end, pair_id) > (event.measured_at, event.is_run_end, event.pair_id)
      ORDER BY measured_at, is_run_end, pair_id LIMIT 1;
    IF TG_OP = 'INSERT' AND following IS NULL AND NOT event.is_run_end THEN
        -- Normal operation: the instrument just appended one more measurement.
        SELECT make_interval(mins => inactivity_minutes) INTO idle FROM run_settings;
        IF continues_run(prior, event, idle) THEN
            UPDATE run_events SET run_id = prior.run_id WHERE pair_id = event.pair_id;
        END IF;
    ELSE
        PERFORM regroup_runs(ARRAY[prior.run_id, event.run_id, following]);
    END IF;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION refresh_run_event()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- assign_battery updates file_pairs after the header and channel are indexed.
    DELETE FROM run_events WHERE pair_id = NEW.pair_id;
    INSERT INTO run_events SELECT s.*, s.pair_id FROM run_event_source s WHERE pair_id = NEW.pair_id;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION refresh_run_threshold()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM regroup_runs();
    RETURN NULL;
END;
$$;

-- Startup replays migrations. Backfill once, in bulk, before enabling incremental updates.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid = 'run_events'::regclass
                   AND tgname = 'update_run_neighbors') THEN
        INSERT INTO run_events SELECT s.*, s.pair_id FROM run_event_source s;
        PERFORM regroup_runs();
    END IF;
END;
$$;
CREATE OR REPLACE TRIGGER update_run_neighbors AFTER INSERT OR DELETE ON run_events
FOR EACH ROW EXECUTE FUNCTION update_run_neighbors();
CREATE OR REPLACE TRIGGER refresh_run_event
AFTER UPDATE OF battery_id, measured_at, instrument_id, is_run_end ON file_pairs
FOR EACH ROW EXECUTE FUNCTION refresh_run_event();
CREATE OR REPLACE TRIGGER refresh_run_threshold AFTER UPDATE OF inactivity_minutes ON run_settings
FOR EACH ROW WHEN (OLD.inactivity_minutes <> NEW.inactivity_minutes) EXECUTE FUNCTION refresh_run_threshold();

CREATE OR REPLACE FUNCTION run_status(anchor run_events)
RETURNS text LANGUAGE sql STABLE STRICT AS $$
    SELECT CASE WHEN anchor.is_run_end THEN 'completed'
                WHEN anchor.measured_at <= CURRENT_TIMESTAMP AND (
                    SELECT e.run_id = anchor.run_id AND
                           e.finished_at + make_interval(mins => s.inactivity_minutes) >= CURRENT_TIMESTAMP
                    FROM run_events e CROSS JOIN run_settings s WHERE e.stream = anchor.stream
                    ORDER BY e.measured_at DESC, e.is_run_end DESC, e.pair_id DESC LIMIT 1
                ) THEN 'active'
                ELSE 'inferred' END
$$;

-- Preserve the original view's first seven columns and closing marker IDs.
CREATE OR REPLACE VIEW test_runs AS
WITH summaries AS (
    SELECT battery_id, run_id, min(measured_at) AS started_at,
           max(measured_at) FILTER (WHERE NOT is_run_end) AS last_measured_at,
           max(finished_at) AS finished_at,
           count(*) FILTER (WHERE NOT is_run_end) AS measurement_count
    FROM run_events GROUP BY battery_id, run_id
)
SELECT a.run_id, s.battery_id, fp.instrument_id, e.tester_id, d.channel_number,
       CASE WHEN a.is_run_end THEN a.measured_at END AS run_ended_at,
       lag(s.finished_at) OVER (PARTITION BY a.stream, s.battery_id ORDER BY s.started_at, a.run_id) AS previous_end,
       s.started_at, s.last_measured_at, s.finished_at, s.measurement_count,
       run_status(a) AS status
FROM summaries s
JOIN run_events a ON a.pair_id = s.run_id
JOIN file_pairs fp ON fp.pair_id = a.pair_id
JOIN test_equipment e ON e.pair_id = a.pair_id
JOIN test_details d ON d.pair_id = a.pair_id;
