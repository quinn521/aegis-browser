"""One-shot rehearsal for the legacy About updater on a disposable hosted VM."""

import base64
import hashlib
import http.server
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import signal
import socketserver
import stat
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from browser import BrowserError, launch
from fixture import API_HOST, ASSET_HOST, Fixture, TransferError, now, serve, sha256
from package import (
    APP, BUNDLE, CHROMIUM, EXECUTABLE, IMAGE_NAME, OLD_LENGTH, OLD_SHA, PRODUCT,
    RehearsalError, Tools, create_dmg, fetch_old, payload, require, stamp, verify_app,
)

ABOUT = "chrome://settings/help"
BOOKMARK_TITLE = "Aegis rehearsal bookmark"
BOOKMARK_URL = "https://aegis-rehearsal.invalid/"
TRANSFER_SECONDS = 75
TRANSFER_POLL_SECONDS = 3
FILE_POLL_SECONDS = 0.25
BAD_OBSERVE_SECONDS = 12
PUBLISH_SECONDS = 25
PUBLISH_STABLE_SECONDS = 2
RENDER_SECONDS = 35
RENDER_HEADING = "Aegis loopback rehearsal"
RENDER_MAX_DIMENSION = 16384
RENDER_MAX_RECEIPT_BYTES = 512


class PublishedDownload(NamedTuple):
    path: Path
    length: int
    directory_key: tuple[int, ...]
    file_key: tuple[int, ...]


def private_downloads(tools):
    # Mirror Chromium's Foundation lookup under the exact browser environment.
    probe = tools.work / "downloads-probe"
    source = b"""#import <Foundation/Foundation.h>
#include <stdio.h>
int main(void) {
  @autoreleasepool {
    NSString *downloads = NSSearchPathForDirectoriesInDomains(
        NSDownloadsDirectory, NSUserDomainMask, YES).firstObject;
    if (!downloads) return 1;
    puts([NSHomeDirectory() fileSystemRepresentation]);
    puts([downloads fileSystemRepresentation]);
    return 0;
  }
}
"""
    tools.run("/usr/bin/clang", "-x", "objective-c", "-framework", "Foundation",
              "-o", probe, "-", data=source)
    home, found = map(Path, os.fsdecode(tools.run(probe).stdout).splitlines())
    downloads = tools.work / "home/Downloads"
    require(home.resolve() == downloads.parent and found.resolve() == downloads
            and not downloads.is_symlink() and not any(downloads.iterdir()),
            "Foundation did not resolve an empty private Downloads directory")
    return downloads


def certificate(tools):
    cert, key = tools.work / "fixture-cert.pem", tools.work / "fixture-key.pem"
    config = tools.work / "fixture-openssl.cnf"
    config.write_text("[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=Aegis legacy rehearsal\n", encoding="ascii")
    tools.run("/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
              "-days", "1", "-config", config, "-addext", f"subjectAltName=DNS:{API_HOST},DNS:{ASSET_HOST}",
              "-keyout", key, "-out", cert)
    pem = tools.run("/usr/bin/openssl", "x509", "-in", cert, "-pubkey", "-noout").stdout
    der = tools.run("/usr/bin/openssl", "pkey", "-pubin", "-outform", "DER", data=pem).stdout
    require(der, "Missing fixture public key")
    return cert, key, base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")


def seed_bookmark(work):
    root = work / "profile/Default"
    root.mkdir(parents=True)
    roots = {}
    for index, (key, name) in enumerate(
            (("bookmark_bar", "Bookmarks bar"), ("other", "Other bookmarks"), ("synced", "Mobile bookmarks")), 1):
        roots[key] = {"id": str(index), "name": name, "type": "folder", "children": [],
                      "date_added": "0", "date_modified": "0", "date_last_used": "0"}
    roots["bookmark_bar"]["children"].append({
        "id": "4", "guid": "204798d3-03b5-474a-8ffb-823492634802", "type": "url",
        "date_added": "13400000000000000", "date_last_used": "0", "name": BOOKMARK_TITLE, "url": BOOKMARK_URL,
    })
    (root / "Bookmarks").write_text(json.dumps({"version": 1, "roots": roots}), encoding="ascii")


def read_bookmark(work):
    try:
        profile = json.loads((work / "profile/Default/Bookmarks").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        raise RehearsalError("Could not read the private profile bookmark file") from None
    pending = list(profile["roots"].values())
    while pending:
        node = pending.pop()
        if node.get("type") == "url" and node.get("name") == BOOKMARK_TITLE and node.get("url") == BOOKMARK_URL:
            return "found"
        pending.extend(node.get("children", []))
    return "missing"


def runtime_version(pipe, evidence, *, timeout):
    product = pipe.call("Browser.getVersion", timeout=timeout).get("product")
    evidence["runtime_product"] = product if isinstance(product, str) else None
    evidence["runtime_chromium_matches"] = bool(isinstance(product, str) and re.search(
        rf"(?<![.0-9]){re.escape(CHROMIUM)}(?![.0-9])", product,
    ))
    require(evidence["runtime_chromium_matches"], "Running browser did not identify as the sealed Chromium build")
    evidence["runtime_chromium"] = CHROMIUM


def require_running(process, stage):
    exit_code = process.poll()
    require(exit_code is None, f"{stage}: browser main process exited ({exit_code})")


def wait_for_transfer(fixture, phase, process, deadline, evidence):
    started = time.monotonic()
    progress = evidence["transfer_progress"] = []
    while True:
        try:
            require_running(process, phase)
            remaining = deadline - time.monotonic()
            require(remaining > 0, f"{phase}: fixture did not complete Latest and DMG within {TRANSFER_SECONDS} seconds")
            rows = fixture.check_transfer(phase, timeout=min(TRANSFER_POLL_SECONDS, remaining))
        finally:
            progress.append({"elapsed_seconds": round(time.monotonic() - started, 3), **fixture.progress(phase)})
        if rows is not None:
            evidence["request_count"] = len(rows)
            require_running(process, phase)
            return


def stat_key(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def observe_bad_download(downloads, initial, process, evidence):
    started = time.monotonic()
    observation = evidence["post_transfer"] = {
        "required_seconds": BAD_OBSERVE_SECONDS, "sample_interval_seconds": FILE_POLL_SECONDS, "samples": 0,
    }
    while True:
        elapsed = time.monotonic() - started
        empty = not any(downloads.iterdir())
        # Directory timestamps also detect entries created and removed between samples.
        unchanged = stat_key(downloads.lstat()) == initial
        alive = process.poll() is None
        observation.update(elapsed_seconds=round(elapsed, 3), samples=observation["samples"] + 1,
                           downloads_empty=empty, downloads_directory_unchanged=unchanged, main_process_alive=alive)
        require(alive, "Bad digest: browser main process exited during observation")
        require(empty and unchanged, "Bad digest: private Downloads changed")
        if elapsed >= BAD_OBSERVE_SECONDS:
            return
        time.sleep(min(FILE_POLL_SECONDS, BAD_OBSERVE_SECONDS - elapsed))


def published_download(downloads, name) -> PublishedDownload | None:
    try:
        entries = list(downloads.iterdir())
        if len(entries) != 1 or not entries[0].name.startswith("GCSA-update-"):
            return None
        directory = entries[0].lstat()
        saved = entries[0] / name
        if not stat.S_ISDIR(directory.st_mode) or list(entries[0].iterdir()) != [saved]:
            return None
        info = saved.lstat()
        if stat.S_ISREG(info.st_mode):
            return PublishedDownload(saved, info.st_size, stat_key(directory), stat_key(info))
    except FileNotFoundError:
        pass  # The updater can rename or remove staging entries while we list them.
    return None


def wait_for_publication(downloads, fixture, process, evidence) -> PublishedDownload:
    started = stable_since = time.monotonic()
    previous = None
    observation = evidence["publication"] = {
        "timeout_seconds": PUBLISH_SECONDS, "required_stable_seconds": PUBLISH_STABLE_SECONDS,
    }
    while True:
        require_running(process, "Good digest publication")
        current = published_download(downloads, fixture.name)
        checked = time.monotonic()
        if current != previous:
            previous, stable_since = current, checked
        elapsed, stable = checked - started, checked - stable_since
        observation["elapsed_seconds"] = round(elapsed, 3)
        observation["final_path_visible"] = current is not None
        if current is not None:
            observation.update(candidate_bytes=current.length, stable_seconds=round(stable, 3))
            if current.length == fixture.length and stable >= PUBLISH_STABLE_SECONDS:
                return current
        require(elapsed < PUBLISH_SECONDS, "Good digest: no stable, full-sized DMG in private Downloads")
        time.sleep(min(FILE_POLL_SECONDS, PUBLISH_SECONDS - elapsed))


def old_attempt(tools, install, downloads, fixture, phase, endpoint, headless, deadline,
                diagnostic) -> PublishedDownload | None:
    require(not any(downloads.iterdir()), "Private Downloads was not empty before the updater attempt")
    initial = stat_key(downloads.lstat())
    require(time.monotonic() < deadline, f"{phase}: updater startup budget expired")
    publication = None
    with launch(install / EXECUTABLE, tools.work, tools.env, [ABOUT], diagnostic,
                headless=headless, endpoint=endpoint) as (pipe, process):
        try:
            runtime_version(pipe, diagnostic, timeout=min(8, deadline - time.monotonic()))
        except (BrowserError, EOFError, BrokenPipeError) as exc:
            diagnostic["startup_error"] = str(exc)
            raise
        wait_for_transfer(fixture, phase, process, deadline, diagnostic)
        if phase == "bad":
            observe_bad_download(downloads, initial, process, diagnostic)
        else:
            publication = wait_for_publication(downloads, fixture, process, diagnostic)
    require(fixture.check_transfer(phase) is not None, f"{phase}: incomplete final request journal")
    if phase == "bad":
        require(not any(downloads.iterdir()) and stat_key(downloads.lstat()) == initial,
                "Bad digest: private Downloads changed before shutdown completed")
    return publication


def old_phase(tools, install, downloads, fixture, phase, endpoint, headless,
              evidence) -> tuple[bool, PublishedDownload | None]:
    deadline = time.monotonic() + TRANSFER_SECONDS
    evidence.update(about={"startup_url": ABOUT, "ui_state": "unobserved"}, transfer_timeout_seconds=TRANSFER_SECONDS)
    diagnostic = {}
    attempts = evidence["attempts"] = [diagnostic]
    try:
        return headless, old_attempt(tools, install, downloads, fixture, phase, endpoint, headless, deadline, diagnostic)
    except (BrowserError, EOFError, BrokenPipeError):
        # Reuse the deadline and the successful bad-phase mode for the good phase.
        if (phase != "bad" or not headless or "startup_error" not in diagnostic or "exit_code" not in diagnostic
                or fixture.progress(phase)["requests_started"] or time.monotonic() >= deadline):
            raise
        diagnostic["startup_fallback"] = "window"
    diagnostic = {}
    attempts.append(diagnostic)
    return False, old_attempt(tools, install, downloads, fixture, phase, endpoint, False, deadline, diagnostic)


def verify_download(tools, downloads, fixture, publication: PublishedDownload, evidence) -> Path:
    require(published_download(downloads, fixture.name) == publication, "Published DMG changed after browser shutdown")
    saved = publication.path
    length, digest = publication.length, sha256(saved)
    evidence.update(published_directory=saved.parent.name, bytes=length, sha256=digest)
    require(length == fixture.length and digest == fixture.digests["good"], "Downloaded DMG seal differs")
    raw = tools.run("/usr/bin/xattr", "-px", "com.apple.quarantine", saved, check=False)
    require(raw.returncode == 0, "Browser-downloaded DMG lacks the system quarantine xattr")
    fields = bytes.fromhex(raw.stdout.decode("ascii")).decode("utf-8").rstrip("\0").split(";")
    require(len(fields) >= 3 and re.fullmatch(r"[0-9a-fA-F]{4,8}", fields[0])
            and re.fullmatch(r"[0-9a-fA-F]{1,16}", fields[1])
            and int(fields[0], 16) > 0 and int(fields[1], 16) > 0, "Invalid system quarantine xattr")
    evidence["quarantine"] = {"present": True, "flags": fields[0], "timestamp_hex": fields[1]}
    origin = tools.run("/usr/bin/xattr", "-px", "com.apple.metadata:kMDItemWhereFroms", saved, check=False)
    if origin.returncode == 0:
        urls = plistlib.loads(bytes.fromhex(origin.stdout.decode("ascii")))
        require(isinstance(urls, list) and fixture.url in urls, "Downloaded DMG source URL differs")
        evidence["where_froms_matches"] = True
    else:
        require(b"No such xattr" in origin.stderr, "Could not read the optional WhereFroms xattr")
        evidence["where_froms_matches"] = None
    require(published_download(downloads, fixture.name) == publication, "Published DMG changed during verification")
    return saved


@contextmanager
def serve_render(evidence):
    nonce = secrets.token_hex(16)
    page_path = f"/render/{nonce}"
    receipt_path = f"{page_path}/receipt"
    heading = f"{RENDER_HEADING} {secrets.token_hex(8)}"
    html = f"""<!doctype html><meta charset="utf-8">
<title></title><h1></h1>
<script nonce="{nonce}">
const heading = document.querySelector('h1');
heading.textContent = {json.dumps(heading)};
document.title = heading.textContent;
requestAnimationFrame(() => {{
    const rect = heading.getBoundingClientRect();
    const style = getComputedStyle(heading);
    const width = Math.ceil(rect.width);
    const height = Math.ceil(rect.height);
    const visible = style.display !== 'none' && style.visibility === 'visible' && Number(style.opacity) > 0;
    if (!visible || !(width > 0 && width <= {RENDER_MAX_DIMENSION}
                      && height > 0 && height <= {RENDER_MAX_DIMENSION})) return;
    fetch({json.dumps(receipt_path)}, {{
        method: 'POST', mode: 'same-origin', credentials: 'omit', redirect: 'error',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{nonce: {json.dumps(nonce)}, heading: heading.textContent, width, height, visible}}),
    }});
}});
</script>""".encode("utf-8")
    rendered = threading.Event()

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return fields

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *_args):
            pass

        def reached(self, path):
            method = self.command.lower()
            evidence[f"{method}_requests"] += 1
            if self.requestline.split()[1] != path:
                return False
            evidence[f"{method}_endpoint_requests"] += 1
            return True

        def allowed_headers(self):
            return self.headers.get_all("Host") == [host] and not any(key in self.headers for key in (
                "Authorization", "Proxy-Authorization", "Cookie", "Range", "Transfer-Encoding",
            ))

        def reply(self, status, body=b""):
            self.close_connection = True
            try:
                self.send_response(status)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                if status != 204:
                    self.send_header("Content-Length", str(len(body)))
                if body:
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    # Keep the same-origin POST's Origin header while limiting referrers.
                    self.send_header("Referrer-Policy", "same-origin")
                    self.send_header("Content-Security-Policy",
                                     f"default-src 'none'; base-uri 'none'; script-src 'nonce-{nonce}'; "
                                     "connect-src 'self'")
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except OSError:
                evidence["response_errors"] += 1
                return False
            return True

        def reject(self, reason):
            evidence["rejections"][reason] += 1
            self.reply(404)

        def send_error(self, code, message=None, explain=None):
            evidence["rejections"]["http_protocol"] += 1
            self.reply(code)

        def do_GET(self):
            if not self.reached(page_path):
                self.reject("get_path")
                return
            if not self.allowed_headers() or self.headers.get_all("Content-Length") not in (None, ["0"]):
                self.reject("get_headers")
                return
            if evidence["get_completed"]:
                self.reject("get_repeated")
                return
            evidence["get_completed"] = self.reply(200, html)

        def do_POST(self):
            if not self.reached(receipt_path):
                self.reject("post_path")
                return
            if not evidence["get_completed"] or rendered.is_set():
                self.reject("post_out_of_sequence")
                return
            if not self.allowed_headers():
                self.reject("post_headers")
                return
            origins = self.headers.get_all("Origin")
            if origins != [origin]:
                self.reject("post_origin_missing" if origins is None else "post_origin")
                return
            media_types = self.headers.get_all("Content-Type", [])
            if len(media_types) != 1 or not re.fullmatch(
                    r'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?',
                    media_types[0].strip(), re.IGNORECASE | re.ASCII):
                self.reject("post_content_type")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", lengths[0])
                    or int(lengths[0]) > RENDER_MAX_RECEIPT_BYTES):
                self.reject("post_content_length")
                return
            length = int(lengths[0])
            try:
                body = self.rfile.read(length)
            except OSError:
                self.reject("post_body_read")
                return
            if len(body) != length:
                self.reject("post_body_read")
                return
            try:
                receipt = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
            except ValueError:
                self.reject("post_json")
                return
            if not isinstance(receipt, dict) or receipt.keys() != {"nonce", "heading", "width", "height", "visible"}:
                self.reject("post_fields")
                return
            if receipt["nonce"] != nonce or receipt["heading"] != heading:
                self.reject("post_challenge")
                return
            if receipt["visible"] is not True or not all(
                    type(receipt[key]) is int and 0 < receipt[key] <= RENDER_MAX_DIMENSION
                    for key in ("width", "height")):
                self.reject("post_layout")
                return
            if self.reply(204):
                del receipt["nonce"]
                evidence["js_receipt"] = {"nonce_matches": True, **receipt}
                rendered.set()

    # Serial handling records the completed GET before handling the page's POST.
    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        host = f"127.0.0.1:{server.server_address[1]}"
        origin = f"http://{host}"
        evidence.update(host=host, document_sha256=hashlib.sha256(html).hexdigest(),
                        get_requests=0, get_endpoint_requests=0, get_completed=False,
                        post_requests=0, post_endpoint_requests=0, js_receipt=None,
                        rejections=Counter(), response_errors=0)
        thread = threading.Thread(target=server.serve_forever, name="render-fixture")
        thread.start()
        try:
            yield origin + page_path, rendered
        finally:
            server.shutdown()
            thread.join()


def verify_loopback(tools, install, evidence):
    launcher = (install / EXECUTABLE).resolve(strict=True)
    require(launcher == install / EXECUTABLE, "Unexpected replacement executable path")
    render = {}
    attempt = {"startup_scheme": "http", "version_source": "Browser.getVersion", "loopback_render": render}
    evidence.update(loopback_timeout_seconds=RENDER_SECONDS, attempts=[attempt])
    with serve_render(render) as (url, rendered):
        deadline = time.monotonic() + RENDER_SECONDS
        with launch(launcher, tools.work, tools.env, [url], attempt, headless=True,
                    allow_loopback=True) as (pipe, process):
            runtime_version(pipe, attempt, timeout=min(8, deadline - time.monotonic()))
            while True:
                require_running(process, "Loopback rendering")
                remaining = deadline - time.monotonic()
                require(remaining > 0, "Timed out waiting for the loopback GET and JavaScript receipt")
                if rendered.wait(min(FILE_POLL_SECONDS, remaining)):
                    break
            require_running(process, "Loopback rendering")
            attempt["main_process_alive_after_render"] = True


class Receipt:
    def __init__(self, directory):
        self.path = directory / "receipt.json"
        self.journal = directory / "requests.jsonl"
        self.journal.touch()
        self.report = {
            "result": "RUNNING", "started": now(), "checkout": os.environ.get("GITHUB_SHA"),
            "mode": "legacy compiled binary with test-only outer metadata",
            "stages": [],
        }

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.report, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)

    def stage(self, name):
        steps = self.report["stages"]
        if steps:
            steps[-1]["result"] = "PASS"
        item = {"stage": name, "result": "RUNNING"}
        steps.append(item)
        self.save()
        print(name, flush=True)
        return item


def rehearse(work, receipt):
    tools = Tools(work)
    for directory in ("home/Downloads", "home/Library", "tmp", "mount", "install", "disk"):
        (work / directory).mkdir(parents=True, exist_ok=True)
    evidence = receipt.stage("Confirm private Downloads and seed the private profile")
    downloads = private_downloads(tools)
    seed_bookmark(work)
    evidence["private_downloads_confirmed"] = True

    evidence = receipt.stage("Fetch and verify the sealed public legacy DMG")
    original = fetch_old(tools, evidence)
    evidence.update(bytes=OLD_LENGTH, sha256=OLD_SHA)
    install = work / "install" / APP
    with tools.mount(original) as mount:
        evidence["original_app"] = verify_app(tools, mount / APP)
        tools.copy(mount / APP, install)
    require(verify_app(tools, install) == evidence["original_app"], "Private old installation differs")
    evidence["original_read_only_mount"] = True

    evidence = receipt.stage("Stamp and package the second private copy")
    image = work / IMAGE_NAME
    disk = work / "disk"
    identity, unchanged, plan_for_dmg = stamp(tools, install, disk / APP)
    (disk / "Applications").symlink_to("/Applications")
    evidence["dmg"] = create_dmg(tools, plan_for_dmg, disk, image)
    digest = sha256(image)
    evidence.update(stamped_app=identity, unchanged_payload_sha256=unchanged, bytes=image.stat().st_size, sha256=digest)

    evidence = receipt.stage("Observe full bad-digest transfer and empty private Downloads")
    fixture = Fixture(image, PRODUCT, digest, receipt.journal)
    cert, key, pin = certificate(tools)
    with serve(fixture, cert, key) as port:
        endpoint = (port, pin)
        evidence.update(source_url=fixture.url, advertised_sha256=fixture.digests["bad"],
                        served_sha256=digest, served_bytes=fixture.length, spki_sha256=pin)
        headless, _ = old_phase(tools, install, downloads, fixture, "bad", endpoint, True, evidence)

        evidence = receipt.stage("Observe full good-digest transfer and verify the published DMG")
        evidence.update(source_url=fixture.url, advertised_sha256=digest, served_sha256=digest, served_bytes=fixture.length)
        fixture.switch_to_good()
        _, publication = old_phase(tools, install, downloads, fixture, "good", endpoint, headless, evidence)
        if publication is None:
            raise RehearsalError("Good digest: missing DMG publication")
    saved = verify_download(tools, downloads, fixture, publication, evidence)
    for phase in ("bad", "good"):
        require(fixture.check_transfer(phase) is not None, f"{phase}: incomplete final request journal")
    before = read_bookmark(work)
    evidence["private_profile_bookmark"] = before
    require(before == "found", "Seeded bookmark missing from the old app's private profile")

    evidence = receipt.stage("Mount the actual downloaded DMG read-only and replace the private app")
    replacement, backup = work / "replacement.app", work / "old.app"
    with tools.mount(saved) as mount:
        mounted = mount / APP
        mounted_payload = payload(mounted)
        require(verify_app(tools, mounted, stamped=True) == identity and mounted_payload == unchanged,
                "Downloaded DMG app does not match the stamped seal and legacy payload")
        tools.copy(mounted, replacement)
    mounted_source = published_download(downloads, fixture.name)
    require(mounted_source is not None and mounted_source.path == saved
            and mounted_source.file_key[:2] == publication.file_key[:2] and mounted_source.length == fixture.length
            and sha256(saved) == digest,
            "Downloaded DMG changed during mounting")
    install.rename(backup)
    try:
        replacement.rename(install)
    except OSError:
        backup.rename(install)
        raise
    require(verify_app(tools, install, stamped=True) == identity and payload(install) == unchanged,
            "Replaced app has a different seal or payload")
    evidence.update(downloaded_sha256=digest, mounted_payload_sha256=mounted_payload,
                    mounted_read_only=True, same_install_path=True, bundle=BUNDLE)

    evidence = receipt.stage("回环渲染")
    bookmark = {"before": before, "after": None, "same_profile": True, "source": "profile/Default/Bookmarks"}
    evidence["bookmark"] = bookmark
    render_verified = False
    try:
        verify_loopback(tools, install, evidence)
        render_verified = True
    finally:
        try:
            bookmark["after"] = read_bookmark(work)
        except Exception:
            bookmark["after"] = "read_error"
            if render_verified:
                raise
    require(bookmark["after"] == "found", "Old bookmark was missing from the private profile after replacement")


class Interrupted(BaseException):
    pass


def interrupt(signum, _frame):
    for event in (signal.SIGALRM, signal.SIGINT, signal.SIGTERM):
        signal.signal(event, signal.SIG_IGN)
    raise Interrupted(f"Interrupted by {signal.Signals(signum).name}")


def main():
    require(sys.platform == "darwin" and platform.machine() == "arm64"
            and platform.mac_ver()[0].split(".")[0] in ("15", "26")
            and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("RUNNER_ARCH") == "ARM64"
            and os.environ.get("GITHUB_EVENT_NAME") == "push"
            and os.environ.get("GITHUB_REF") == "refs/heads/feat/macos-legacy-dmg-ci-rehearsal",
            "Requires the dedicated push workflow on a GitHub-hosted macOS 15 or 26 arm64 runner")
    os.umask(0o077)
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    require(runner_temp.is_dir() and runner_temp.stat().st_uid == os.getuid(), "Invalid runner temporary directory")
    directory = Path(tempfile.mkdtemp(prefix="legacy-dmg-receipts-", dir=runner_temp))
    receipt = Receipt(directory)
    receipt.save()
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"receipts={directory}\n")
    for event in (signal.SIGALRM, signal.SIGINT, signal.SIGTERM):
        signal.signal(event, interrupt)
    signal.alarm(560)  # Leave time for cleanup and artifact upload before the CI timeout.
    work = Path(tempfile.mkdtemp(prefix="legacy-dmg-work-", dir=runner_temp))
    try:
        rehearse(work, receipt)
        receipt.report["stages"][-1]["result"] = receipt.report["result"] = "PASS"
    except (RehearsalError, BrowserError, TransferError, EOFError, Interrupted, BrokenPipeError) as exc:
        receipt.report.update(result="FAIL", reason=str(exc))
    except Exception as exc:
        # Raw tool/browser output and arbitrary exception text can contain paths or credentials.
        receipt.report.update(result="FAIL", reason=f"Unexpected {type(exc).__name__}")
    finally:
        signal.alarm(0)
        try:
            Tools(work).detach()
        except RehearsalError:
            if (work / "mount").is_mount():
                receipt.report["cleanup"] = "Private mount remained attached"
        if not (work / "mount").is_mount():
            try:
                shutil.rmtree(work)
            except OSError:
                receipt.report["cleanup"] = "Could not remove temporary files"
        if "cleanup" in receipt.report and receipt.report["result"] == "PASS":
            receipt.report.update(result="FAIL", reason=receipt.report["cleanup"])
        if receipt.report["result"] == "FAIL" and receipt.report["stages"]:
            receipt.report["stages"][-1]["result"] = "FAIL"
        receipt.report["finished"] = now()
        receipt.save()
    print(receipt.report["result"], receipt.report.get("reason", ""), flush=True)
    return 0 if receipt.report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
