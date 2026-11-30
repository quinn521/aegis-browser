"""Collect official Android version evidence for the standalone candidate build."""
import datetime as dt
from importlib import import_module
from pathlib import Path
import sys
from subprocess import TimeoutExpired

upstream = import_module("check-chromium-upstream")


def check(output):
    now = dt.datetime.now(dt.timezone.utc)
    report = {"checkedAt": now.isoformat(), "sources": {}, "candidates": {}, "errors": []}
    urls = upstream.source_urls(now)
    payloads = upstream.fetch_sources({key: urls[key] for key in
                                       ("announcements", "AndroidDash", "AndroidHistory")}, report)
    posts = upstream.parse_posts(payloads, report)
    if not report["errors"]:
        try:
            android = upstream.select_candidate("Android", payloads["AndroidDash"],
                                                payloads["AndroidHistory"], posts)
            tag = upstream.verified_tag(android["version"], android["commit"], {})
            report["sources"]["AndroidTag"] = tag
            report["candidates"]["Android"] = {**android, "tagUrl": tag["url"]}
        except (KeyError, ValueError, RuntimeError, OSError, TimeoutExpired) as error:
            report["errors"].append({"source": "Android", "message": str(error)})
    report["status"] = "incomplete" if report["errors"] else "checked"
    output.mkdir(parents=True, exist_ok=True)
    upstream.atomic_json(output / "latest.json", report)
    return report


if __name__ == "__main__":
    sys.exit(bool(check(Path(sys.argv[1]))["errors"]))
