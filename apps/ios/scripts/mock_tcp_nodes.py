"""Read operator-provided node exports for the loopback account fixture only."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from private_alpha_nodes import validated_route


def read_routes(files):
    """Preserve file order. Labels never become node identities or app resources."""
    routes = {}
    for filename in files:
        path = Path(filename)
        text = path.read_text(encoding="utf-8-sig")
        entries = json.loads(text) if path.suffix == ".json" else text.splitlines()
        if isinstance(entries, dict):
            if entries.get("schemaVersion") != 1 or not isinstance(entries.get("nodes"), list):
                raise ValueError("Expected a version 1 mock node catalogue")
            records = entries["nodes"]
            if not all(isinstance(record, dict) and isinstance(record.get("protocol"), str) for record in records):
                raise ValueError("Invalid mock node record")
            entries = [record.get("shareURI") for record in records if record["protocol"] == "vless"]
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ValueError("Expected a list of node links")
        for entry in entries:
            link = entry.strip().partition("#")[0]
            if not link.startswith("vless://"):
                continue
            query = parse_qs(urlsplit(link).query)
            if (query.get("type", ["tcp"]), query.get("security"), query.get("flow")) != (
                    ["tcp"], ["reality"], ["xtls-rprx-vision"]):
                continue
            _, identity = validated_route(link, anchor=True)
            routes.setdefault(identity, link)
    if not 1 <= len(routes) <= 128:
        raise ValueError("Expected 1–128 distinct TCP REALITY nodes")
    return list(routes.values())
