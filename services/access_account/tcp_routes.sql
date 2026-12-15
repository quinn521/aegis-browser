-- Operator provisioning for one signed-in device and one active billing period.
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS tcp_reality_nodes (
    session_hash BLOB NOT NULL REFERENCES sessions(token_hash) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    period_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 0 AND 127),
    share_uri TEXT NOT NULL CHECK (length(share_uri) BETWEEN 1 AND 8192),
    PRIMARY KEY(session_hash, account_id, period_id, ordinal),
    FOREIGN KEY(account_id, period_id) REFERENCES plans(account_id, period_id) ON DELETE CASCADE
) STRICT;
