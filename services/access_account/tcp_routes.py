"""TCP-only catalogue projected within the entitlement read transaction."""


def catalogue(db, identity, session_hash, allowance, now):
    account, period = identity["id"], identity["period_id"]
    result = dict(accountId=account, periodId=period, issuedAt=now, expiresAt=now, nodes=[])
    if (allowance["status"] != "active" or allowance["freshness"] == "unavailable"
            or allowance.get("availableBytes") == "0"):
        return result
    result["expiresAt"] = min(now + 60_000, identity["session_expiry"], identity["period_end"], allowance["expiresAt"])
    rows = db.execute("""SELECT share_uri FROM tcp_reality_nodes
                         WHERE session_hash=? AND account_id=? AND period_id=? ORDER BY ordinal""",
                      (session_hash, account, period))
    result["nodes"] = [row["share_uri"] for row in rows]
    return result
