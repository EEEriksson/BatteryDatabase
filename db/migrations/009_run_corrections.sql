-- Tie corrections to immutable measurements, since a run ID can change on
-- late arrival or closure. Header re-indexing can replace run_events rows.
-- A null merge_from starts a new run at pair_id. Otherwise the two IDs
-- bracket the original idle gap, including any later arrivals within it.
CREATE TABLE IF NOT EXISTS run_corrections (
    pair_id uuid PRIMARY KEY REFERENCES test_headers ON DELETE CASCADE,
    merge_from uuid REFERENCES test_headers ON DELETE CASCADE,
    CHECK (pair_id <> merge_from)
);
CREATE INDEX IF NOT EXISTS run_correction_origin ON run_corrections (merge_from)
    WHERE merge_from IS NOT NULL;

-- Used by both the append fast path and the chronological regrouping pass.
-- Real end markers, channel ordering and battery identity still take priority.
CREATE OR REPLACE FUNCTION continues_run(prior run_events, current_event run_events, idle interval)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT CASE
        WHEN prior.pair_id IS NULL OR prior.is_run_end OR prior.stream <> current_event.stream
             OR prior.battery_id <> current_event.battery_id THEN false
        WHEN current_event.is_run_end THEN true
        WHEN EXISTS (SELECT FROM run_corrections c
                     WHERE c.pair_id = current_event.pair_id AND c.merge_from IS NULL) THEN false
        WHEN current_event.measured_at <= prior.finished_at + idle THEN true
        ELSE EXISTS (
            SELECT FROM run_corrections c
            JOIN run_events lo ON lo.pair_id = c.merge_from
            JOIN run_events hi ON hi.pair_id = c.pair_id
            WHERE c.merge_from IS NOT NULL
              AND lo.stream = current_event.stream AND hi.stream = current_event.stream
              AND lo.battery_id = current_event.battery_id AND hi.battery_id = current_event.battery_id
              AND (lo.measured_at, lo.pair_id) <= (prior.measured_at, prior.pair_id)
              AND (hi.measured_at, hi.pair_id) >= (current_event.measured_at, current_event.pair_id)
        )
    END
$$;
