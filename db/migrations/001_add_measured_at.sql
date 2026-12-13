ALTER TABLE file_pairs ADD COLUMN IF NOT EXISTS measured_at TIMESTAMP WITH TIME ZONE;
CREATE INDEX IF NOT EXISTS file_pairs_measured_at_idx ON file_pairs (measured_at);
