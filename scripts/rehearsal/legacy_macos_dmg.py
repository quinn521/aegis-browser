"""One-shot rehearsal for the legacy About updater on a disposable hosted VM."""

import base64
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
from pathlib import Path

from browser import BrowserError, launch
from fixture import API_HOST, ASSET_HOST, Fixture, now, serve, sha256
from package import (
    APP, BUNDLE, CHROMIUM, EXECUTABLE, IMAGE_NAME, OLD_LENGTH, OLD_PRODUCT, OLD_SHA, PRODUCT,
    RehearsalError, Tools, create_dmg, fetch_old, payload, require, stamp, verify_app,
)

ABOUT = "chrome://settings/help"
BOOKMARKS = "chrome://bookmarks/"
BOOKMARK_TITLE = "Aegis rehearsal bookmark"
BOOKMARK_URL = "https://aegis-rehearsal.invalid/"
BAD_MESSAGES = (
    "Installer verification or saving failed. The package was not kept.",
    "安装包校验、系统安全检查或保存失败，未保留更新包。",
    "安裝套件驗證、系統安全檢查或儲存失敗，未保留安裝套件。",
)
READY_MESSAGES = (
    "The installer is ready. Install it manually.",
    "安装包已就绪，请手动安装。",
    "安裝套件已就緒，請手動安裝。",
)
TERMINAL_ERRORS = {
    "Could not check for updates. Check your connection and retry.": "release_check_failed",
    "The update download failed or is incomplete. Please retry.": "transfer_failed",
    "Invalid release or integrity information. Update stopped.": "release_metadata_rejected",
    "No official release update is available.": "release_unavailable",
}
ABOUT_STATE = """(() => {
  function find(root) {
    const about = root.querySelector('settings-about-page');
    if (about) return about;
    for (const element of root.querySelectorAll('*')) {
      const match = element.shadowRoot && find(element.shadowRoot);
      if (match) return match;
    }
    return null;
  }
  const page = find(document);
  const root = page?.shadowRoot;
  if (!root || !root.querySelector('.product-title')?.getClientRects().length) return null;
  const reveal = root.querySelector('#aegisShowUpdate');
  const alert = root.querySelector('#updateStatusMessage [role=alert]');
  return {
    url: location.href,
    labels: Array.from(root.querySelectorAll('.product-heading .secondary'), e => e.innerText.trim()),
    alert: alert?.getClientRects().length ? alert.innerText.trim() : '',
    ready: Boolean(page.currentUpdateStatusEvent_?.aegisUpdateReady),
    reveal: Boolean(reveal && !reveal.hidden && reveal.getClientRects().length),
  };
})()"""
OFFLINE_HTML = """<!doctype html><meta charset="utf-8">
<title>Aegis offline rehearsal</title><h1>Aegis offline rehearsal</h1>
<canvas width="32" height="32"></canvas>
<script>
const canvas = document.querySelector('canvas');
const context = canvas.getContext('2d');
context.fillStyle = 'rgb(23, 79, 146)';
context.fillRect(0, 0, 32, 32);
canvas.dataset.pixel = Array.from(context.getImageData(8, 8, 1, 1).data).join(',');
</script>"""
OFFLINE_STATE = """document.readyState === 'complete' && {
  heading: document.querySelector('h1')?.innerText,
  pixel: document.querySelector('canvas')?.dataset.pixel,
  visible: Boolean(document.querySelector('h1')?.getClientRects().length),
}"""
BOOKMARK_STATE = f"""new Promise(resolve => {{
  if (!chrome.bookmarks?.search) return resolve(null);
  chrome.bookmarks.search({{url: {json.dumps(BOOKMARK_URL)}}}, nodes => {{
    resolve(chrome.runtime.lastError ? null :
      nodes.some(node => node.title === {json.dumps(BOOKMARK_TITLE)} && node.url === {json.dumps(BOOKMARK_URL)}));
  }});
}})"""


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


def read_bookmark(pipe):
    try:
        session = pipe.page(BOOKMARKS, timeout=7)
        found = pipe.read(session, BOOKMARK_STATE)
        return "found" if found else ("missing" if found is False else "API unavailable")
    except (BrowserError, EOFError, BrokenPipeError):
        return "startup tab or API unavailable"


def runtime_version(pipe, evidence):
    product = pipe.call("Browser.getVersion").get("product", "")
    evidence["runtime_chromium_matches"] = bool(re.search(rf"(?<![.0-9]){re.escape(CHROMIUM)}(?![.0-9])", product))
    require(evidence["runtime_chromium_matches"], "Running browser did not identify as the sealed Chromium build")
    evidence["runtime_chromium"] = CHROMIUM


def observe_about(pipe, phase, evidence):
    session = pipe.page(ABOUT)
    runtime_version(pipe, evidence)
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        state = pipe.read(session, ABOUT_STATE)
        if state:
            label = {OLD_PRODUCT, "Ver 7.5 (345)", "Ver 7.5.0 (345)"}.intersection(state["labels"])
            if not label or state["url"] != ABOUT:
                time.sleep(0.25)
                continue
            alert = state["alert"]
            status = TERMINAL_ERRORS.get(alert, "other alert" if alert else "waiting for alert")
            if alert in BAD_MESSAGES:
                status = "verification_or_saving_rejected"
            elif alert in READY_MESSAGES:
                status = "installer_ready"
            evidence["about"] = {"url": ABOUT, "product": OLD_PRODUCT, "status": status,
                                 "ready": state["ready"], "reveal_visible": state["reveal"]}
            if phase == "bad" and status == "verification_or_saving_rejected":
                require(not state["ready"] and not state["reveal"], "Rejected download appeared ready")
                return
            if phase == "good" and status == "installer_ready" and state["ready"] and state["reveal"]:
                return
            if phase == "good" and status == "verification_or_saving_rejected":
                raise RehearsalError("Correct-digest installer was rejected during verification or saving")
            if phase == "bad" and status == "installer_ready":
                raise RehearsalError("Bad-digest installer appeared ready")
            if alert in TERMINAL_ERRORS:
                raise BrowserError(f"{phase}: About reported {status}")
        time.sleep(0.25)
    raise BrowserError(f"{phase}: About did not show the expected update outcome")


def old_attempt(tools, install, fixture, phase, endpoint, headless, evidence):
    downloads = tools.work / "home/Downloads"
    require(not any(downloads.iterdir()), "Private Downloads was not empty before the updater attempt")
    diagnostic = {}
    evidence.setdefault(phase, []).append(diagnostic)
    urls = [ABOUT] if phase == "bad" else [BOOKMARKS, ABOUT]
    with launch(install / EXECUTABLE, tools.work, tools.env, urls, diagnostic,
                headless=headless, endpoint=endpoint) as pipe:
        observe_about(pipe, phase, diagnostic)
        if phase == "good":
            diagnostic["bookmark"] = read_bookmark(pipe)
    diagnostic["request_count"] = len(fixture.check_transfer(phase))
    if phase == "bad":
        require(not any(downloads.iterdir()), "Bad digest left entries in private Downloads")
        diagnostic["downloads_empty"] = True
    return diagnostic


def old_phase(tools, install, fixture, phase, endpoint, headless, evidence):
    try:
        return old_attempt(tools, install, fixture, phase, endpoint, headless, evidence)
    except (BrowserError, EOFError, BrokenPipeError) as exc:
        # A window is a startup fallback only. Keep each transfer single and attributable.
        with fixture.lock:
            requested = any(row["phase"] == phase for row in fixture.requests)
        if not headless or requested:
            raise
        evidence[phase][-1]["startup_fallback"] = str(exc)
        return old_attempt(tools, install, fixture, phase, endpoint, False, evidence)


def verify_download(tools, downloads, fixture, evidence):
    entries = list(downloads.iterdir())
    require(len(entries) == 1 and entries[0].name.startswith("GCSA-update-")
            and entries[0].is_dir() and not entries[0].is_symlink(), "Expected one private GCSA-update directory")
    saved = entries[0] / fixture.name
    require(list(entries[0].iterdir()) == [saved] and stat.S_ISREG(saved.lstat().st_mode),
            "Expected one regular browser-downloaded DMG")
    length, digest = saved.stat().st_size, sha256(saved)
    evidence.update(bytes=length, sha256=digest)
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
    return saved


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

    evidence = receipt.stage("Observe bad-digest transfer and explicit rejection")
    fixture = Fixture(image, PRODUCT, digest, receipt.journal)
    cert, key, pin = certificate(tools)
    with serve(fixture, cert, key) as port:
        endpoint = (port, pin)
        evidence.update(source_url=fixture.url, advertised_sha256=fixture.digests["bad"],
                        served_sha256=digest, spki_sha256=pin)
        bad = old_phase(tools, install, fixture, "bad", endpoint, True, evidence)

        evidence = receipt.stage("Observe good-digest transfer, ready state and saved DMG")
        evidence.update(source_url=fixture.url, advertised_sha256=digest)
        fixture.switch_to_good()
        old = old_phase(tools, install, fixture, "good", endpoint, bad["mode"] == "headless", evidence)
        saved = verify_download(tools, downloads, fixture, evidence)
    for phase in ("bad", "good"):
        fixture.check_transfer(phase)

    evidence = receipt.stage("Mount the actual downloaded DMG read-only and replace the private app")
    replacement, backup = work / "replacement.app", work / "old.app"
    with tools.mount(saved) as mount:
        mounted = mount / APP
        require(verify_app(tools, mounted, stamped=True) == identity and payload(mounted) == unchanged,
                "Downloaded DMG app does not match the stamped seal and legacy payload")
        tools.copy(mounted, replacement)
    require(saved.stat().st_size == fixture.length and sha256(saved) == digest, "Downloaded DMG changed during mounting")
    install.rename(backup)
    try:
        replacement.rename(install)
    except OSError:
        backup.rename(install)
        raise
    require(verify_app(tools, install, stamped=True) == identity, "Replaced app has a different seal")
    evidence.update(downloaded_sha256=digest, mounted_read_only=True, same_install_path=True, bundle=BUNDLE)

    evidence = receipt.stage("Launch the replacement in a window and verify offline DOM rendering")
    offline = work / "offline.html"
    offline.write_text(OFFLINE_HTML, encoding="utf-8")
    url = offline.as_uri()
    with launch(install / EXECUTABLE, work, tools.env, [BOOKMARKS, url], evidence) as pipe:
        session = pipe.page(url)
        runtime_version(pipe, evidence)
        expected = {"heading": "Aegis offline rehearsal", "pixel": "23,79,146,255", "visible": True}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if pipe.read(session, OFFLINE_STATE) == expected:
                evidence["offline_dom"] = expected
                break
            time.sleep(0.25)
        require("offline_dom" in evidence, "Replacement did not render the offline DOM and canvas")
        new = read_bookmark(pipe)
        evidence["bookmark"] = {"before": old["bookmark"], "after": new, "same_profile": True}
        require(not (old["bookmark"] == "found" and new == "missing"), "Old bookmark was missing after replacement")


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
    except (RehearsalError, BrowserError, EOFError, Interrupted, BrokenPipeError) as exc:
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
