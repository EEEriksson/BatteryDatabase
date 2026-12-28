-- Instrument headers may arrive without a registered operator.
ALTER TABLE file_pairs ALTER COLUMN user_id DROP NOT NULL;

-- Keep the calibration and device properties as recorded at measurement time.
CREATE OR REPLACE VIEW test_equipment AS
SELECT pair_id, header->>'schema_version' AS schema_version,
       header->'instrument'->>'tester_id' AS tester_id,
       header->'instrument'->>'model' AS model,
       header->'instrument'->>'serial_number' AS serial_number,
       COALESCE(header#>>'{test,location}', header#>>'{instrument,location}') AS location,
       header->'instrument'->>'firmware_version' AS firmware_version,
       header->'instrument'->>'last_calibration_date' AS last_calibration_date,
       header->'device'->>'device_id' AS device_id,
       header->'device'->'attributes' AS attributes,
       header#>>'{device,batch}' AS batch,
       header#>>'{device,serial_number}' AS device_serial_number
FROM test_headers;

CREATE OR REPLACE VIEW test_device_attributes AS
SELECT pair_id, device_id, a.key AS attribute_name,
       a.value->'value' AS attribute_value, a.value->>'unit' AS unit
FROM test_equipment
CROSS JOIN LATERAL jsonb_each(
    CASE WHEN jsonb_typeof(attributes) = 'object' THEN attributes ELSE '{}'::jsonb END
) AS a;
