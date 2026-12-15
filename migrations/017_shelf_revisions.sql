CREATE TABLE IF NOT EXISTS shelf_revisions (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    revision TEXT NOT NULL,
    fingerprints TEXT NOT NULL,
    UNIQUE(scope, revision)
);
CREATE INDEX IF NOT EXISTS shelf_revision_recent ON shelf_revisions(scope, sequence DESC);
