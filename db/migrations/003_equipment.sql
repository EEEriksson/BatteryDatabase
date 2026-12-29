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
       COALESCE(header#>>'{device,device_label}', header#>>'{device,device_id}') AS device_id,
       COALESCE(header#>'{device,family,attributes}', header#>'{device,attributes}') AS attributes,
       COALESCE(header#>>'{device,family,batch}', header#>>'{device,batch}',
                header#>>'{device,attributes,Lot / Batch Number,value}') AS batch,
       COALESCE(header#>>'{device,internal_serial}', header#>>'{device,serial_number}') AS device_serial_number,
       header#>>'{device,family,production_date}' AS production_date,
       header#>>'{device,age,description}' AS age_description,
       header#>'{device,age,cycles}' AS age_cycles,
       header#>>'{device,age,unit}' AS age_unit,
       COALESCE(header#>>'{device,project,name}',
                header#>>'{device,attributes,Project Code,value}') AS device_project,
       header#>>'{device,project,customer}' AS customer,
       CASE COALESCE(header#>>'{test,test_conditions,saturated,value}',
                     header#>>'{test,test_conditions,saturated}')
           WHEN 'true' THEN true WHEN 'false' THEN false
       END AS saturated,
       header#>'{test,test_conditions,end_voltage}' AS end_voltage
FROM test_headers;

CREATE OR REPLACE VIEW test_device_attributes AS
SELECT pair_id, device_id, a.key AS attribute_name,
       a.value->'value' AS attribute_value, a.value->>'unit' AS unit
FROM test_equipment
CROSS JOIN LATERAL jsonb_each(
    CASE WHEN jsonb_typeof(attributes) = 'object' THEN attributes ELSE '{}'::jsonb END
) AS a;
