"""The two HTTPS routes understood by the published Aegis updater."""

import hashlib
import http.server
import json
import re
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

API_HOST = "api.github.com"
ASSET_HOST = "github.com"
REPOSITORY = "/gcsagroup/aegis-browser"
API_PATH = f"/repos{REPOSITORY}/releases/latest"
RELEASES_URL = f"https://{ASSET_HOST}{REPOSITORY}/releases"
CHUNK = 1024 * 1024
MAX_BYTES = 2 * 1024**3


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class TransferError(RuntimeError):
    pass


class Fixture:
    def __init__(self, image, version, digest, journal):
        self.image = image
        self.length = image.stat().st_size
        if not 0 < self.length <= MAX_BYTES or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid fixture asset length or SHA-256")
        self.name = f"GCSA-aegis-{version}-mac-arm64.dmg"
        self.tag = f"v{version}"
        self.asset_path = f"{REPOSITORY}/releases/download/{self.tag}/{self.name}"
        self.url = f"https://{ASSET_HOST}{self.asset_path}"
        wrong = ("0" if digest[0] != "0" else "1") + digest[1:]
        self.digests = {"bad": wrong, "good": digest}
        self.phase = "bad"
        self.journal = journal
        self.requests = []
        self.started = dict.fromkeys(self.digests, 0)
        self.lock = threading.Condition()

    def switch_to_good(self):
        with self.lock:
            self.phase = "good"

    def begin_request(self):
        with self.lock:
            phase = self.phase
            self.started[phase] += 1
            self.lock.notify_all()
            return phase

    def record(self, request):
        with self.lock:
            self.requests.append(request)
            with self.journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(request) + "\n")
            self.lock.notify_all()

    def progress(self, phase):
        with self.lock:
            return {
                "requests_started": self.started[phase],
                "responses_logged": sum(row["phase"] == phase for row in self.requests),
            }

    def check_transfer(self, phase: str, *, timeout: float = 0) -> list[dict] | None:
        advertised = self.digests[phase]
        expected = {
            "latest": (API_HOST, API_PATH, len(self.release(advertised))),
            "asset": (ASSET_HOST, self.asset_path, self.length),
        }
        deadline = time.monotonic() + timeout
        with self.lock:
            while True:
                rows = [row for row in self.requests if row["phase"] == phase]
                routes = {row["route"] for row in rows}
                if "rejected" in routes:
                    raise TransferError(f"{phase}: fixture rejected an unexpected HTTP request")
                if self.started[phase] > len(expected) or len(routes) != len(rows):
                    raise TransferError(f"{phase}: fixture received extra requests")
                for row in rows:
                    route = row["route"]
                    if (row["host"], row["path"], row["length"]) != expected[route] or row["status"] != 200:
                        raise TransferError(f"{phase}: unexpected {route} response metadata")
                    if row["sent"] != row["length"]:
                        raise TransferError(f"{phase}: incomplete {route} response")
                    if route == "latest" and row["digest_advertised"] != advertised:
                        raise TransferError(f"{phase}: Latest advertised an unexpected digest")
                    if route == "asset" and row["sha256_sent"] != self.digests["good"]:
                        raise TransferError(f"{phase}: fixture sent different DMG bytes")
                if routes == expected.keys():
                    return rows
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.lock.wait(remaining)

    def release(self, digest):
        return json.dumps({
            "tag_name": self.tag, "draft": False, "prerelease": False,
            "assets": [{
                "name": self.name, "state": "uploaded", "size": self.length,
                "digest": f"sha256:{digest}", "browser_download_url": self.url,
            }],
        }).encode("utf-8")


class Server(http.server.ThreadingHTTPServer):
    def process_request_thread(self, request, address):
        try:
            request.settimeout(10)
            with self.tls.wrap_socket(request, server_side=True) as secured:
                self.finish_request(secured, address)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        fixture = self.server.fixture
        phase = fixture.begin_request()
        fixture.record({
            "time": now(), "phase": phase, "route": "rejected", "status": code,
            "length": 0, "sent": 0,
        })
        super().send_error(code, message, explain)

    def do_GET(self):
        fixture = self.server.fixture
        phase = fixture.begin_request()
        host = self.headers.get("Host")
        authorized = (
            self.headers.get_all("Host") == [host]
            and host == getattr(self.connection, "fixture_host", None)
            and self.headers.get_all("User-Agent") == ["GCSA-aegis-Updater"]
            and not any(key in self.headers for key in (
                "Authorization", "Proxy-Authorization", "Cookie", "Range", "Transfer-Encoding",
            ))
            and self.headers.get_all("Content-Length") in (None, ["0"])
        )
        route = "rejected"
        length = sent = 0
        status = 404
        asset_hash = None
        try:
            if authorized and (host, self.path) == (API_HOST, API_PATH):
                route = "latest"
                data = fixture.release(fixture.digests[phase])
                length = len(data)
                status = 200
                self.reply(status, length, "application/json")
                self.wfile.write(data)
                sent = length
            elif authorized and (host, self.path) == (ASSET_HOST, fixture.asset_path):
                route = "asset"
                length = fixture.length
                status = 200
                asset_hash = hashlib.sha256()
                self.reply(status, length, "application/octet-stream")
                with fixture.image.open("rb") as image:
                    while chunk := image.read(CHUNK):
                        self.wfile.write(chunk)
                        asset_hash.update(chunk)
                        sent += len(chunk)
            else:
                self.reply(status, length, "text/plain")
        finally:
            fixture.record({
                "time": now(), "phase": phase, "route": route, "status": status,
                "host": host if route != "rejected" else None,
                "path": self.path if route != "rejected" else None,
                "digest_advertised": fixture.digests[phase] if route == "latest" else None,
                "sha256_sent": asset_hash.hexdigest() if asset_hash is not None else None,
                "length": length, "sent": sent,
            })

    def reply(self, status, length, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True


@contextmanager
def serve(fixture, cert, key):
    def verify_sni(connection, name, _context):
        if name not in (API_HOST, ASSET_HOST):
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        connection.fixture_host = name
        return None

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    tls.set_servername_callback(verify_sni)
    key.unlink()
    with Server(("127.0.0.1", 0), Handler) as server:
        server.fixture = fixture
        server.tls = tls
        thread = threading.Thread(target=server.serve_forever, name="release-fixture")
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
