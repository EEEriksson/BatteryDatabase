CREATE TABLE IF NOT EXISTS test_headers (
    pair_id UUID PRIMARY KEY REFERENCES file_pairs(pair_id) ON DELETE CASCADE,
    header JSONB NOT NULL CHECK (jsonb_typeof(header) = 'object'),
    header_filename TEXT NOT NULL,
    data_filename TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS file_pairs_catalog_idx
    ON file_pairs (measured_at DESC NULLS LAST, pair_id);
