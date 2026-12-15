CREATE TABLE IF NOT EXISTS reader_pairing (
    server TEXT NOT NULL, owner INTEGER NOT NULL, digest TEXT NOT NULL,
    expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(server, owner), UNIQUE(server, digest)
);
CREATE TABLE IF NOT EXISTS paired_readers (
    id TEXT PRIMARY KEY, server TEXT NOT NULL, owner INTEGER NOT NULL,
    digest TEXT UNIQUE NOT NULL, name TEXT NOT NULL, created INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS by_reader_owner ON paired_readers(server,owner);
CREATE TABLE IF NOT EXISTS reader_cache (
    server TEXT NOT NULL, owner INTEGER NOT NULL, kind TEXT NOT NULL, shelf INTEGER NOT NULL,
    requested INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0, saved INTEGER NOT NULL DEFAULT 0,
    payload BLOB, PRIMARY KEY(server,owner,kind,shelf)
);
CREATE TABLE IF NOT EXISTS reader_uploads (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL REFERENCES paired_readers(id) ON DELETE CASCADE,
    op TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL, payload BLOB,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    due INTEGER NOT NULL, created INTEGER NOT NULL, result BLOB, error INTEGER, UNIQUE(device,op)
);
CREATE INDEX IF NOT EXISTS reader_upload_due ON reader_uploads(state,due);
