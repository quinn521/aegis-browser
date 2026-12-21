-- One peer configuration per signed-in device and billing period.
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS awg_nodes (
    session_hash BLOB NOT NULL REFERENCES sessions(token_hash) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    period_id TEXT NOT NULL,
    profile TEXT NOT NULL CHECK (length(CAST(profile AS BLOB)) BETWEEN 1 AND 16384),
    PRIMARY KEY(session_hash, account_id, period_id),
    FOREIGN KEY(account_id, period_id) REFERENCES plans(account_id, period_id) ON DELETE CASCADE
) STRICT;
