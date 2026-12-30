-- Index measurement thresholds in volts without changing the source header.
-- Older readings may be bare numbers or numeric strings. A missing unit means V.
CREATE OR REPLACE FUNCTION test_voltage_volts(reading jsonb)
RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    amount text := btrim(CASE WHEN jsonb_typeof(reading) = 'object'
                              THEN reading->>'value' ELSE reading#>>'{}' END);
    unit text := btrim(COALESCE(reading->>'unit', ''));
BEGIN
    -- Bound decimal length and exponent before casting untrusted header text.
    -- This also keeps the normalized value representable as a JSON float.
    IF amount IS NULL OR length(amount) > 64
       OR amount !~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?0*[0-9]{1,2})?$' THEN
        RETURN NULL;
    END IF;
    IF unit IN ('V', 'v', '') THEN
        RETURN amount::numeric;
    ELSIF unit IN ('mV', 'mv') THEN
        RETURN amount::numeric * 0.001;
    END IF;
    RETURN NULL;
END;
$$;

-- Compute once for existing rows and on header writes, never while scanning pages.
ALTER TABLE test_headers
    ADD COLUMN IF NOT EXISTS start_voltage_v numeric GENERATED ALWAYS AS
        (test_voltage_volts(header#>'{test,test_conditions,start_voltage}')) STORED,
    ADD COLUMN IF NOT EXISTS end_voltage_v numeric GENERATED ALWAYS AS
        (test_voltage_volts(header#>'{test,test_conditions,end_voltage}')) STORED;

CREATE INDEX IF NOT EXISTS test_start_voltage_idx ON test_headers (start_voltage_v);
CREATE INDEX IF NOT EXISTS test_end_voltage_idx ON test_headers (end_voltage_v);
