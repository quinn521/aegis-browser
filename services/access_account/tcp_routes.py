"""TCP-only catalogue projected within the entitlement read transaction."""


_REALITY = """SELECT share_uri FROM tcp_reality_nodes
             WHERE session_hash=? AND account_id=? AND period_id=? ORDER BY ordinal"""
_AWG = """SELECT profile FROM awg_nodes WHERE session_hash=? AND account_id=? AND period_id=?"""


def catalogue(db, identity, session_hash, allowance, now):
    return _catalogue(db, identity, session_hash, allowance, now, _REALITY)


def awg_catalogue(db, identity, session_hash, allowance, now):
    return _catalogue(db, identity, session_hash, allowance, now, _AWG)


def _catalogue(db, identity, session_hash, allowance, now, query):
    account, period = identity["id"], identity["period_id"]
    result = dict(accountId=account, periodId=period, issuedAt=now, expiresAt=now, nodes=[])
    if (allowance["status"] != "active" or allowance["freshness"] == "unavailable"
            or allowance.get("availableBytes") == "0"):
        return result
    result["expiresAt"] = min(now + 60_000, identity["session_expiry"], identity["period_end"], allowance["expiresAt"])
    rows = db.execute(query, (session_hash, account, period))
    result["nodes"] = [row[0] for row in rows]
    return result
