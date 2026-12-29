-- A snapshot per upload keeps changes to a cell or test setup local to that test.
CREATE TABLE IF NOT EXISTS test_details (
    pair_id uuid PRIMARY KEY REFERENCES test_headers ON DELETE CASCADE,
    manufacturer text, device_model text, family text,
    file_name text, timezone text, channel_number integer, operator_name text,
    test_type text, procedure_name text, description text, project text, comment text,
    spacing_type text, lin_separation numeric, log_separation numeric, log_unit text
);

CREATE TABLE IF NOT EXISTS test_parameters (
    pair_id uuid REFERENCES test_details ON DELETE CASCADE,
    section text CHECK (section IN ('test_conditions', 'signal_parameters')),
    name text,
    value jsonb NOT NULL,
    unit text,
    PRIMARY KEY (pair_id, section, name)
);

CREATE OR REPLACE FUNCTION index_test_details(id uuid, doc jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    d jsonb := doc->'device';
    f jsonb := d->'family';
    t jsonb := doc->'test';
    spacing jsonb := t#>'{signal_parameters,spacing}';
BEGIN
    INSERT INTO test_details (
        pair_id, manufacturer, device_model, family, file_name, timezone,
        channel_number, operator_name, test_type, procedure_name, description,
        project, comment, spacing_type, lin_separation, log_separation, log_unit
    ) VALUES (
        id, COALESCE(f->>'manufacturer', d->>'manufacturer'), COALESCE(f->>'model', d->>'model'),
        CASE WHEN jsonb_typeof(f) = 'object' THEN COALESCE(f->>'family', f->>'value')
             ELSE d->>'family' END,
        t->>'file_name', t->>'timezone',
        CASE WHEN pg_input_is_valid(t->>'channel_number', 'integer')
             THEN (t->>'channel_number')::integer END,
        t->>'operator', t->>'test_type', t->>'procedure_name', t->>'description',
        t->>'project', t->>'comment', spacing->>'type',
        CASE WHEN jsonb_typeof(spacing->'lin_separation') = 'number'
             THEN (spacing->'lin_separation')::numeric END,
        CASE WHEN jsonb_typeof(spacing#>'{log_separation,value}') = 'number'
             THEN (spacing#>'{log_separation,value}')::numeric END,
        spacing#>>'{log_separation,unit}'
    );

    INSERT INTO test_parameters (pair_id, section, name, value, unit)
    SELECT id, s.section, p.key, COALESCE(p.value->'value', p.value), p.value->>'unit'
    FROM (VALUES ('test_conditions'), ('signal_parameters')) s(section)
    CROSS JOIN LATERAL jsonb_each(
        CASE WHEN jsonb_typeof(t->s.section) = 'object' THEN t->s.section ELSE '{}'::jsonb END
    ) p
    WHERE p.value->'value' IS NOT NULL
       OR (s.section = 'test_conditions' AND p.key = 'saturated');
END;
$$;

CREATE OR REPLACE FUNCTION refresh_test_details()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        DELETE FROM test_details WHERE pair_id = NEW.pair_id;
    END IF;
    IF jsonb_typeof(NEW.header->'device') = 'object' THEN
        PERFORM index_test_details(NEW.pair_id, NEW.header);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER refresh_test_details
AFTER INSERT OR UPDATE OF header ON test_headers
FOR EACH ROW EXECUTE FUNCTION refresh_test_details();

-- Startup replays migrations. Only populate previously unseen nested headers.
SELECT index_test_details(h.pair_id, h.header)
FROM test_headers h LEFT JOIN test_details d USING (pair_id)
WHERE d.pair_id IS NULL AND jsonb_typeof(h.header->'device') = 'object';
