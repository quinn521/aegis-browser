"""Project the currently authorized login session into a short-lived browser route catalogue."""


def catalogue(db, identity, session_hash, allowance, now):
    account, period = identity["id"], identity["period_id"]
    result = dict(accountId=account, periodId=period, issuedAt=now, expiresAt=now, nodes=[])
    if allowance["status"] != "active" or allowance["freshness"] == "unavailable":
        return result
    expiry = min(now + 60_000, identity["session_expiry"], identity["period_end"], allowance["expiresAt"])
    if expiry <= now:
        return result
    result["expiresAt"] = expiry
    rows = db.execute("""SELECT * FROM web_route_nodes
                         WHERE account_id=? AND session_hash=? AND period_id=? ORDER BY mode""",
                      (account, session_hash, period))
    for row in rows:
        result["nodes"].append(dict(version=1, id=row["node_id"], revision=row["revision"],
                                    mode=row["mode"], node=row["client_config"], relayHost=row["relay_host"],
                                    gateway=row["gateway"], bearerToken=row["gateway_token"]))
    return result
