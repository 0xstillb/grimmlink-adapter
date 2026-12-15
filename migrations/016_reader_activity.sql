CREATE TABLE IF NOT EXISTS reader_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    book_hash TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    source TEXT NOT NULL,
    device_name TEXT NOT NULL,
    fraction REAL NOT NULL,
    position TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(server, owner_id, book_hash, operation_id)
);
CREATE INDEX IF NOT EXISTS reader_position_order ON reader_positions(server, owner_id, book_hash, id DESC);

CREATE TABLE IF NOT EXISTS reader_devices (
    server TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    device_key TEXT NOT NULL,
    device_name TEXT NOT NULL,
    source TEXT NOT NULL,
    last_attempt INTEGER NOT NULL,
    last_success INTEGER,
    outcome TEXT NOT NULL,
    error_code INTEGER,
    PRIMARY KEY(server, owner_id, device_key)
);
