ALTER TABLE reader_cache ADD COLUMN revision TEXT;
ALTER TABLE reader_cache ADD COLUMN book_count INTEGER;
CREATE TABLE IF NOT EXISTS reader_inventory (
    device TEXT NOT NULL REFERENCES paired_readers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, shelf INTEGER NOT NULL, revision TEXT NOT NULL,
    reported INTEGER NOT NULL, PRIMARY KEY(device, kind, shelf)
);
CREATE INDEX IF NOT EXISTS reader_upload_order ON reader_uploads(device,kind,target,state,seq);
