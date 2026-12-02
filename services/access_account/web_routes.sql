-- Operator-managed subscription nodes. Replace a complete row in one transaction.
PRAGMA foreign_keys = ON;
BEGIN;
CREATE TABLE IF NOT EXISTS web_route_nodes (
    account_id TEXT NOT NULL,
    session_hash BLOB NOT NULL REFERENCES sessions(token_hash) ON DELETE CASCADE,
    period_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode = 'reality'),
    node_id TEXT NOT NULL CHECK(length(node_id) BETWEEN 1 AND 128),
    revision INTEGER NOT NULL CHECK(revision > 0),
    client_config TEXT NOT NULL CHECK(length(client_config) BETWEEN 1 AND 16384),
    relay_host TEXT NOT NULL,
    gateway TEXT NOT NULL,
    gateway_token TEXT NOT NULL CHECK(length(gateway_token) BETWEEN 16 AND 512),
    PRIMARY KEY(account_id, session_hash, period_id, mode),
    FOREIGN KEY(account_id, period_id) REFERENCES plans(account_id, period_id) ON DELETE CASCADE
) STRICT;
COMMIT;
