-- Retain baselines, pending intents and old results even when a book leaves
-- the library. Only the current activity view filters absent books.
ALTER TABLE metadata_items ADD COLUMN is_present INTEGER NOT NULL DEFAULT 1;
