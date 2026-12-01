"""Collect official Android version evidence for the standalone candidate build."""
import datetime as dt
from importlib import import_module
from pathlib import Path
import sys

upstream = import_module("check-chromium-upstream")


def check(output):
    now = dt.datetime.now(dt.timezone.utc)
    report = {"checkedAt": now.isoformat(), "securityAssessment": "not-performed",
              "sources": {}, "candidates": {}, "errors": []}
    urls = upstream.source_urls(now)
    payloads = upstream.fetch_sources({key: urls[key] for key in
                                       ("announcements", "AndroidDash", "AndroidHistory")}, report)
    posts = upstream.parse_posts(payloads, report)
    if not report["errors"]:
        try:
            android = upstream.select_candidate("Android", payloads["AndroidDash"],
                                                payloads["AndroidHistory"], posts)
            cache = {}
            tag = upstream.verified_tag(android["version"], android["commit"], cache)
            payloads["AndroidTag"] = cache[android["version"]][0]
            report["sources"]["AndroidTag"] = tag
            report["candidates"]["Android"] = {**android, "tagUrl": tag["url"]}
        except Exception as error:
            report["errors"].append({"source": "Android", "message": str(error)})
    report["status"] = "incomplete" if report["errors"] else "checked"
    output.mkdir(parents=True, exist_ok=True)
    sources = output / "sources"
    sources.mkdir(exist_ok=True)
    for payload in payloads.values():
        upstream.atomic_json(sources / (upstream.digest(payload) + ".json"), payload)
    upstream.atomic_json(output / "latest.json", report)
    return report


if __name__ == "__main__":
    sys.exit(bool(check(Path(sys.argv[1]))["errors"]))
