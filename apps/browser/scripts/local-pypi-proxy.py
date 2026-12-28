#!/usr/bin/env python3
"""Tiny PyPI-simple merge proxy: local wheels + pypi.org.

vpython uses pip --isolated with a single --index-url, so we must:
- serve local wheels (e.g. crcmod, which has no public binary)
- still expose ALL upstream versions (local-only index.html would hide them)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from contextlib import ExitStack
from functools import lru_cache
from html import escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

PYPI = "https://pypi.org"


def compatible_crcmod_payload(path: Path, arch: str) -> bool:
    # crcmod is built from source when a public binary is unavailable. Under
    # QEMU the interpreter's wheel tag and the native compiler can disagree.
    if path.name.split("-", 1)[0].lower() != "crcmod":
        return True
    machine = {"x86_64": 62, "aarch64": 183}[arch]
    try:
        with zipfile.ZipFile(path) as wheel:
            for entry in wheel.infolist():
                if not re.search(r"\.so(?:\.|$)", Path(entry.filename).name) or entry.is_dir():
                    continue
                with wheel.open(entry) as extension:
                    header = extension.read(20)
                if (len(header) != 20 or header[:7] != bytes.fromhex("7f454c46020101")
                        or int.from_bytes(header[16:18], "little") != 3
                        or int.from_bytes(header[18:20], "little") != machine):
                    return False
    except (OSError, RuntimeError, zipfile.BadZipFile):
        return False
    return True


def wheel_url(wheelhouse: Path, wheel: Path) -> str:
    return "/" + quote(wheel.relative_to(wheelhouse).as_posix())


def wheel_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=512)
def wheel_digest(wheel: Path, identity: tuple[int, ...]) -> str:
    digest = hashlib.sha256()
    with wheel.open("rb") as stream:
        if wheel_identity(os.fstat(stream.fileno())) != identity:
            raise OSError("wheel changed before verification")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        if wheel_identity(os.fstat(stream.fileno())) != identity:
            raise OSError("wheel changed during verification")
    return digest.hexdigest()


class UpstreamWheelLinks(HTMLParser):
    def __init__(self, markup: str, wheelhouse: Path, local: list[Path]) -> None:
        super().__init__()
        self.wheelhouse = wheelhouse
        self.local = {wheel.name: wheel for wheel in local}
        self.filenames: set[str] = set()
        self.replacements: list[tuple[int, int, str]] = []
        self.line_offsets = [0, *(match.end() for match in re.finditer("\n", markup))]
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a" or not (href := dict(attrs).get("href")):
            return
        try:
            url = urlsplit(href)
        except ValueError:
            return
        filename = unquote(url.path.rsplit("/", 1)[-1])
        self.filenames.add(filename)
        wheel = self.local.get(filename)
        expected = re.fullmatch(r"sha256=([0-9a-fA-F]{64})", url.fragment)
        if wheel is None or expected is None:
            return

        try:
            info = wheel.stat()
            if not stat.S_ISREG(info.st_mode):
                return
            identity = wheel_identity(info)
            if wheel_digest(wheel, identity) != expected[1].lower() or wheel_identity(wheel.stat()) != identity:
                return
        except OSError:
            return

        local_href = f"{wheel_url(self.wheelhouse, wheel)}#{url.fragment}"
        # The cached wheel has the authoritative bytes, but separate metadata
        # and signature files remain at the upstream distribution URL.
        sidecars = {"data-core-metadata", "data-dist-info-metadata", "data-gpg-sig", "data-provenance"}
        kept = [(name, local_href if name == "href" else value)
                for name, value in attrs if name not in sidecars]
        attributes = "".join(
            f' {name}="{escape(value, quote=True)}"' if value is not None else f" {name}"
            for name, value in kept
        )
        line, column = self.getpos()
        start = self.line_offsets[line - 1] + column
        original = self.get_starttag_text()
        assert original is not None
        self.replacements.append((start, start + len(original), f"<a{attributes}>"))

    def with_cached_links(self, markup: str) -> str:
        parts = []
        previous = 0
        for start, end, anchor in self.replacements:
            parts.extend((markup[previous:start], anchor))
            previous = end
        parts.append(markup[previous:])
        return "".join(parts)

class Handler(BaseHTTPRequestHandler):
    # Limit time without socket progress, including clients that never send a request.
    timeout = 5
    wheelhouse: Path
    wheelhouse_id: str | None = None
    wheel_arch: str | None = None

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[aegis-pypi] " + (fmt % args) + "\n")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        # Direct local wheel / file
        local_file = self._local_file(path)
        if local_file is not None:
            self._send_file(local_file)
            return

        # /simple/<pkg>/ → merge local wheel links into upstream simple HTML
        m = re.match(r"^/simple/([^/]+)/?$", path)
        if m:
            self._send_merged_simple(m.group(1))
            return

        # Root /simple/ → local package list + note
        if path in {"/simple", "/simple/"}:
            self._send_bytes(self._root_simple_html(), "text/html; charset=utf-8")
            return

        self._proxy(path)

    def do_HEAD(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        local_file = self._local_file(path)
        if local_file is not None:
            self._send_file(local_file, include_body=False)
            return

        if path in {"/simple", "/simple/"}:
            self._send_bytes(
                self._root_simple_html(),
                "text/html; charset=utf-8",
                include_body=False,
            )
            return

        m = re.match(r"^/simple/([^/]+)/?$", path)
        if m:
            self._send_merged_simple(m.group(1), include_body=False)
            return

        self._proxy(path, method="HEAD")

    def _local_file(self, path: str) -> Path | None:
        rel = (unquote(path) if path.endswith(".whl") else path).lstrip("/")
        # Logs, endpoint files and locks share the cache with public wheels.
        if not rel or "\0" in rel or rel.endswith("/") or Path(rel).anchor or any(part.startswith(".") for part in Path(rel).parts):
            return None
        # /simple/<pkg>/<file.whl>
        candidate = self.wheelhouse / rel
        if candidate.is_file():
            if candidate.suffix == ".whl" and self.wheel_arch and not compatible_crcmod_payload(candidate, self.wheel_arch):
                return None
            return candidate
        # also allow /<file.whl> at wheelhouse root
        candidate = self.wheelhouse / Path(rel).name
        if candidate.is_file() and candidate.suffix == ".whl":
            if self.wheel_arch and not compatible_crcmod_payload(candidate, self.wheel_arch):
                return None
            return candidate
        return None

    def _local_wheels(self, pkg: str) -> list[Path]:
        pkg = pkg.lower().replace("_", "-")
        # PEP 503 normalized names
        dirs = [
            self.wheelhouse / "simple" / pkg,
            self.wheelhouse / "simple" / pkg.replace("-", "_"),
        ]
        out: list[Path] = []
        for d in dirs:
            if d.is_dir():
                out.extend(sorted(d.glob("*.whl")))
        # wheelhouse root fallback
        for whl in self.wheelhouse.glob("*.whl"):
            name = whl.name.split("-", 1)[0].lower().replace("_", "-")
            if name == pkg:
                out.append(whl)
        # dedupe
        seen = set()
        uniq = []
        for w in out:
            if self.wheel_arch is not None:
                if not compatible_crcmod_payload(w, self.wheel_arch):
                    continue
                platforms = w.stem.rsplit("-", 1)[-1].split(".")
                if not any(tag == "any" or
                           (tag.startswith(("linux_", "manylinux", "musllinux"))
                            and tag.endswith(f"_{self.wheel_arch}"))
                           for tag in platforms):
                    continue
            if w.name not in seen:
                seen.add(w.name)
                uniq.append(w)
        return uniq

    def _send_merged_simple(self, pkg: str, include_body: bool = True) -> None:
        local = self._local_wheels(pkg)
        # Preserve the fast local response for the unscoped proxy.
        # For Linux sync, pip needs the upstream choices as well: a cached
        # wheel may match the CPU but have a different ABI or pinned version.
        if local and self.wheel_arch is None:
            self._send_bytes(
                self._local_simple_html(local),
                "text/html; charset=utf-8",
                include_body=include_body,
            )
            return

        upstream = ""
        try:
            upstream = self._fetch_simple_html(pkg)
        except Exception as e:  # noqa: BLE001
            self.log_message("upstream miss %s: %s", pkg, e)

        if not upstream and not local:
            self.send_error(404, f"no such project: {pkg}")
            return

        if not upstream:
            self._send_bytes(
                self._local_simple_html(local),
                "text/html; charset=utf-8",
                include_body=include_body,
            )
            return

        if local:
            links = UpstreamWheelLinks(upstream, self.wheelhouse, local)
            upstream = links.with_cached_links(upstream)
            inject = "".join(
                f'<a href="{wheel_url(self.wheelhouse, wheel)}">{escape(wheel.name)}</a><br/>\n'
                for wheel in local
                if wheel.name not in links.filenames
            )
            if inject:
                upstream, added = re.subn(
                    r"(?i)<body\b[^>]*>",
                    lambda match: match.group(0) + "\n" + inject,
                    upstream,
                    count=1,
                )
                if not added:
                    upstream = inject + upstream
        self._send_bytes(
            upstream.encode(),
            "text/html; charset=utf-8",
            include_body=include_body,
        )

    def _local_simple_html(self, local: list[Path]) -> bytes:
        links = "\n".join(
            f'<a href="{wheel_url(self.wheelhouse, wheel)}">{escape(wheel.name)}</a><br/>'
            for wheel in local
        )
        return f"<!DOCTYPE html><html><body>\n{links}\n</body></html>\n".encode()

    def _root_simple_html(self) -> bytes:
        pkgs = sorted(
            {
                p.name
                for p in (self.wheelhouse / "simple").iterdir()
                if p.is_dir()
            }
        ) if (self.wheelhouse / "simple").is_dir() else []
        links = "\n".join(f'<a href="{p}/">{p}</a><br/>' for p in pkgs)
        return (
            "<!DOCTYPE html><html><body>\n"
            "<!-- local packages; unknown names are proxied to pypi.org -->\n"
            f"{links}\n</body></html>\n"
        ).encode()

    def _fetch_simple_html(self, pkg: str) -> str:
        """Use the upstream HTML when combining it with a Linux wheel cache."""
        opener = self._opener()
        url = f"{PYPI}/simple/{pkg}/"
        accept = "application/vnd.pypi.simple.v1+html, text/html;q=0.9"
        if self.wheel_arch is None:
            accept = "application/vnd.pypi.simple.v1+json, text/html;q=0.8"
        headers = {
            "User-Agent": "gcsa-aegis-pypi-proxy",
            "Accept": accept,
        }
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=8) as resp:
            raw = resp.read()
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        text = raw.decode("utf-8", errors="replace")
        if self.wheel_arch is not None:
            if ctype not in ("application/vnd.pypi.simple.v1+html", "text/html"):
                raise ValueError(f"Expected an upstream HTML index, got {ctype!r}")
            return text
        if "json" in ctype or text.lstrip().startswith("{"):
            import json

            data = json.loads(text)
            links = []
            for f in data.get("files") or []:
                name = f.get("filename") or ""
                href = f.get("url") or ""
                if name and href:
                    links.append(f'<a href="{href}">{name}</a>')
            return (
                "<!DOCTYPE html><html><body>\n"
                + "\n".join(links)
                + "\n</body></html>\n"
            )
        return text

    def _fetch_text(self, url: str) -> str:
        opener = self._opener()
        req = urllib.request.Request(url, headers={"User-Agent": "gcsa-aegis-pypi-proxy"})
        with opener.open(req, timeout=8) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def _opener(self):
        proxy = (
            os.environ.get("https_proxy")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("http_proxy")
            or os.environ.get("HTTP_PROXY")
        )
        if proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
        return urllib.request.build_opener()

    def _proxy(self, path: str, method: str = "GET") -> None:
        url = PYPI + path
        try:
            opener = self._opener()
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "gcsa-aegis-pypi-proxy"},
                method=method,
            )
            with opener.open(req, timeout=90) as resp:
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
                if method == "HEAD":
                    self.send_response(resp.status)
                    self.send_header("Content-Type", ctype)
                    content_length = resp.headers.get("Content-Length")
                    if content_length is not None:
                        self.send_header("Content-Length", content_length)
                    self.end_headers()
                else:
                    self._send_bytes(resp.read(), ctype)
        except urllib.error.HTTPError as e:
            body = b"" if method == "HEAD" else e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", e.headers.get("Content-Type", "text/plain"))
            content_length = e.headers.get("Content-Length")
            if method != "HEAD":
                content_length = str(len(body))
            if content_length is not None:
                self.send_header("Content-Length", content_length)
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
        except Exception as e:  # noqa: BLE001
            msg = str(e).encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(msg)

    def _send_file(self, path: Path, include_body: bool = True) -> None:
        size = path.stat().st_size
        ctype = (
            "text/html; charset=utf-8"
            if path.suffix in {".html", ""}
            else "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        if include_body:
            with path.open("rb") as wheel:
                while chunk := wheel.read(64 * 1024):
                    self._write_body(chunk)

    def _write_body(self, data: bytes) -> None:
        # send() starts a new inactivity timeout after every partial write.
        remaining = memoryview(data)
        while remaining:
            sent = self.connection.send(remaining)
            if not sent:
                raise ConnectionError("wheel client closed its socket")
            remaining = remaining[sent:]

    def _send_bytes(
        self, data: bytes, ctype: str, include_body: bool = True
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if self.path.split("?", 1)[0] in {"/simple", "/simple/"}:
            identity = self.wheelhouse_id or hashlib.sha256(os.fsencode(self.wheelhouse.resolve())).hexdigest()
            self.send_header("X-Aegis-Wheelhouse", identity)
            if self.wheel_arch is not None:
                self.send_header("X-Aegis-Wheel-Arch", self.wheel_arch)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if include_body:
            self._write_body(data)


class WheelProxyServer(ThreadingHTTPServer):
    # ThreadingMixIn closes the listener before joining non-daemon workers.
    daemon_threads = False
    endpoint: Path
    identity: os.stat_result

    def owns_endpoint(self) -> bool:
        try:
            entry = self.endpoint.lstat()
            return entry.st_nlink == 1 and os.path.samestat(self.identity, entry)
        except OSError:
            return False

    def verify_request(self, request, client_address) -> bool:
        # The cache may have moved while accept() was waiting on this port.
        return self.owns_endpoint()


def open_endpoint(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, 0o666)
    try:
        entry = os.fstat(fd)
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise ValueError(f"Expected a regular, singly linked proxy endpoint: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_endpoint(path: str, with_port: bool) -> str:
    with open(path, "rb", opener=open_endpoint) as record:
        data = record.read(65)
    fields = rb"([1-9][0-9]{0,19})"
    if with_port:
        fields += rb" ([1-9][0-9]{0,4})"
    match = re.fullmatch(fields + rb"\n", data)
    if not match or (with_port and int(match[2]) > 65535):
        raise ValueError("Invalid wheel proxy endpoint record")
    return data[:-1].decode("ascii")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wheelhouse", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4173)
    ap.add_argument("--wheel-arch", choices=("x86_64", "aarch64"))
    args = ap.parse_args()
    if args.port == 0 and args.wheel_arch is None:
        ap.error("automatic ports require --wheel-arch")
    # Monitor the configured path so retargeting a cache alias retires the
    # listener even when the old directory and its PID file still exist.
    published_dir = Path(args.wheelhouse).absolute()
    served_dir = published_dir.resolve(strict=True)
    # The process cwd keeps accepted requests on this directory even if the
    # wheel cache is renamed and another directory takes its published name.
    os.chdir(served_dir)
    Handler.wheelhouse = Path(".")
    Handler.wheelhouse_id = hashlib.sha256(os.fsencode(served_dir)).hexdigest()
    Handler.wheel_arch = args.wheel_arch
    with ExitStack() as resources:
        if args.port == 0:
            import fcntl

            endpoint = Handler.wheelhouse / f".pypi-proxy-{args.wheel_arch}.endpoint"
            lease = resources.enter_context(open(endpoint, "a+", opener=open_endpoint))
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            identity = os.fstat(lease.fileno())
            if identity.st_nlink != 1 or not os.path.samestat(identity, endpoint.lstat()):
                raise ValueError(f"Proxy endpoint changed before publication: {endpoint}")
            lease.truncate(0)

        httpd = resources.enter_context(WheelProxyServer((args.host, args.port), Handler))
        port = httpd.server_port
        if args.port == 0:
            # Keep the endpoint record on the locked inode. Replacing the cache
            # concurrently must not publish this port into the new directory.
            lease.write(f"{os.getpid()} {port}\n")
            lease.flush()
        else:
            endpoint = Handler.wheelhouse / f".pypi-proxy-{port}.pid"
            # Keep the published inode open for the lifetime of this listener.
            lease = resources.enter_context(tempfile.NamedTemporaryFile(mode="w", dir=endpoint.parent, delete=False))
            staging = Path(lease.name).name
            try:
                lease.write(f"{os.getpid()}\n")
                lease.flush()
                identity = os.fstat(lease.fileno())
                os.replace(staging, endpoint)
            finally:
                Path(staging).unlink(missing_ok=True)
        httpd.endpoint = published_dir / endpoint.name
        httpd.identity = identity
        print(
            f"aegis-pypi-proxy on http://{args.host}:{port}/simple/  "
            f"wheelhouse={published_dir}",
            flush=True,
        )
        httpd.timeout = 0.5
        while httpd.owns_endpoint():
            httpd.handle_request()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
