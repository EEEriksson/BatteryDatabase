-- Local supplier information applies to this label only. Leave the recorded
-- manufacturer and the original JSON and MAT files untouched.
INSERT INTO battery_providers (name) VALUES ('Husqvarna')
ON CONFLICT DO NOTHING;

INSERT INTO battery_provider_overrides (device_label, provider_id)
SELECT 'NMC622-LD17', provider_id FROM battery_providers WHERE lower(name) = 'husqvarna'
ON CONFLICT (device_label) DO NOTHING;

-- Keep the battery ID for existing bookmarks. If separate uploads had already
-- created the target battery, attach the earlier history to that same battery.
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT b.battery_id, b.device_label, b.batch, o.provider_id
        FROM batteries b
        JOIN battery_provider_overrides o ON o.device_label = upper(btrim(b.device_label))
        WHERE b.provider_id IS DISTINCT FROM o.provider_id
          AND EXISTS (SELECT FROM file_pairs fp WHERE fp.battery_id = b.battery_id)
        ORDER BY b.provider_id NULLS FIRST, b.battery_id
    LOOP
        IF EXISTS (
            SELECT FROM batteries WHERE provider_id = item.provider_id
              AND device_label = item.device_label AND batch IS NOT DISTINCT FROM item.batch
        ) THEN
            PERFORM assign_battery(pair_id) FROM file_pairs WHERE battery_id = item.battery_id;
        ELSE
            UPDATE batteries SET provider_id = item.provider_id WHERE battery_id = item.battery_id;
        END IF;
    END LOOP;
END;
$$;
