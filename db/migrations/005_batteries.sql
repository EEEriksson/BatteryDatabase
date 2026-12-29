-- A label such as Sam33G3-1 can be reused in different batches. Keep the
-- original cells/file_pairs links for older clients and give each physical
-- battery a persistent identity scoped to its provider and batch.
CREATE TABLE IF NOT EXISTS battery_providers (
    provider_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL CHECK (btrim(name) <> '')
);
CREATE UNIQUE INDEX IF NOT EXISTS battery_provider_name_idx ON battery_providers (lower(name));

-- A battery's supplier can differ from the manufacturer in its instrument header.
CREATE TABLE IF NOT EXISTS battery_provider_overrides (
    device_label text PRIMARY KEY,
    provider_id uuid NOT NULL REFERENCES battery_providers
);

CREATE TABLE IF NOT EXISTS batteries (
    battery_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider_id uuid REFERENCES battery_providers,
    device_label text NOT NULL,
    batch text,
    internal_serial text,
    family text,
    model text,
    production_date date,
    UNIQUE NULLS NOT DISTINCT (provider_id, device_label, batch)
);

ALTER TABLE file_pairs ADD COLUMN IF NOT EXISTS battery_id uuid REFERENCES batteries;
ALTER TABLE file_pairs ADD COLUMN IF NOT EXISTS is_run_end boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS battery_history_idx ON file_pairs (battery_id, measured_at DESC);
CREATE INDEX IF NOT EXISTS battery_end_idx ON file_pairs (battery_id, measured_at) WHERE is_run_end;

CREATE OR REPLACE FUNCTION assign_battery(id uuid)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    rec record;
    provider uuid;
    battery uuid;
BEGIN
    SELECT COALESCE(e.device_id, c.cell_name) AS label, NULLIF(btrim(d.manufacturer), '') AS manufacturer,
           NULLIF(btrim(e.batch), '') AS batch, e.device_serial_number AS serial,
           d.family, d.device_model, e.production_date
      INTO rec
      FROM file_pairs fp
      LEFT JOIN cells c USING (cell_id)
      LEFT JOIN test_equipment e USING (pair_id)
      LEFT JOIN test_details d USING (pair_id)
     WHERE fp.pair_id = id;

    IF rec.label IS NULL THEN
        RETURN;
    END IF;
    -- Match the original MATLAB labels to their new, batch-independent format.
    IF rec.family = '33G3' AND rec.label = 'Sam33' || rec.batch || '-' || rec.serial THEN
        rec.label := 'Sam33G3-' || rec.serial;
    END IF;
    SELECT provider_id INTO provider FROM battery_provider_overrides
    WHERE device_label = upper(btrim(rec.label));
    IF provider IS NULL AND rec.manufacturer IS NOT NULL THEN
        INSERT INTO battery_providers (name) VALUES (rec.manufacturer)
        ON CONFLICT DO NOTHING;
        SELECT provider_id INTO provider FROM battery_providers WHERE lower(name) = lower(rec.manufacturer);
    END IF;

    INSERT INTO batteries (provider_id, device_label, batch, internal_serial, family, model, production_date)
    VALUES (provider, rec.label, rec.batch, rec.serial, rec.family, rec.device_model,
            CASE WHEN pg_input_is_valid(rec.production_date, 'date') THEN rec.production_date::date END)
    ON CONFLICT (provider_id, device_label, batch) DO UPDATE SET
        internal_serial = COALESCE(batteries.internal_serial, EXCLUDED.internal_serial),
        family = COALESCE(batteries.family, EXCLUDED.family),
        model = COALESCE(batteries.model, EXCLUDED.model),
        production_date = COALESCE(batteries.production_date, EXCLUDED.production_date)
    RETURNING battery_id INTO battery;

    UPDATE file_pairs SET battery_id = battery WHERE pair_id = id;
END;
$$;

-- Fires on the indexed snapshot, including when a header is re-indexed.
CREATE OR REPLACE FUNCTION link_battery()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM assign_battery(NEW.pair_id);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER link_battery
AFTER INSERT ON test_details
FOR EACH ROW EXECUTE FUNCTION link_battery();

CREATE OR REPLACE TRIGGER link_flat_battery
AFTER INSERT OR UPDATE OF header ON test_headers
FOR EACH ROW WHEN (jsonb_typeof(NEW.header->'device') IS DISTINCT FROM 'object')
EXECUTE FUNCTION link_battery();

-- Previous headers already have test_details. Flat headers can have just a cell.
DO $$
DECLARE
    item uuid;
BEGIN
    FOR item IN SELECT pair_id FROM file_pairs WHERE battery_id IS NULL AND cell_id IS NOT NULL
    LOOP
        PERFORM assign_battery(item);
    END LOOP;
END;
$$;

-- Each final state closes the interval after the preceding marker. Compute the
-- bounds from markers only, so upload order does not affect run membership.
CREATE OR REPLACE VIEW test_runs AS
SELECT fp.pair_id AS run_id, fp.battery_id, fp.instrument_id, e.tester_id,
       d.channel_number, fp.measured_at AS run_ended_at,
       lag(fp.measured_at) OVER (
           PARTITION BY fp.battery_id, fp.instrument_id, e.tester_id, d.channel_number
           ORDER BY fp.measured_at, fp.pair_id
       ) AS previous_end
FROM file_pairs fp
JOIN test_equipment e USING (pair_id)
JOIN test_details d USING (pair_id)
WHERE fp.is_run_end;

CREATE OR REPLACE VIEW battery_catalog AS
SELECT b.battery_id, b.provider_id, p.name AS provider_name, b.device_label, b.family,
       b.model, b.batch, b.internal_serial, b.production_date,
       count(*) FILTER (WHERE NOT fp.is_run_end) AS measurement_count,
       count(*) FILTER (WHERE fp.is_run_end) AS run_end_count,
       min(fp.measured_at) AS first_seen, max(fp.measured_at) AS last_seen,
       string_agg(DISTINCT d.manufacturer, ', ' ORDER BY d.manufacturer) AS manufacturer
FROM batteries b
JOIN file_pairs fp USING (battery_id)
LEFT JOIN battery_providers p USING (provider_id)
LEFT JOIN test_details d USING (pair_id)
GROUP BY b.battery_id, p.name;
