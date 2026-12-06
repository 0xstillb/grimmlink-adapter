CREATE TABLE metadata_run_results (
    run_id TEXT NOT NULL REFERENCES metadata_runs(id) ON DELETE CASCADE,
    book_id INTEGER NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (run_id, book_id)
) WITHOUT ROWID;

CREATE TABLE metadata_retry_targets (
    run_id TEXT NOT NULL REFERENCES metadata_runs(id) ON DELETE CASCADE,
    book_id INTEGER NOT NULL,
    title TEXT,
    PRIMARY KEY (run_id, book_id)
) WITHOUT ROWID;
