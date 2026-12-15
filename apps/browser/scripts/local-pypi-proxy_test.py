#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import importlib.util
import io
import multiprocessing
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote


SCRIPT = Path(__file__).with_name("local-pypi-proxy.py")
SPEC = importlib.util.spec_from_file_location("local_pypi_proxy", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
PROXY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROXY)


STABLE_WHEEL = "demo_package-2.0-cp311-cp311-manylinux2014_x86_64.whl"
STABLE_BYTES = b"cached stable wheel fixture"
STABLE_HASH = hashlib.sha256(STABLE_BYTES).hexdigest()
YANKED_WHEEL = "demo_package-3.0-py3-none-any.whl"
YANKED_BYTES = b"cached copy of the withdrawn file"
YANKED_HASH = hashlib.sha256(YANKED_BYTES).hexdigest()


class FakeResponse:
    def __init__(
        self,
        body: bytes,
        content_type: str,
        content_length: str,
    ) -> None:
        self.body = body
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": content_length,
        }
        self.status = 200

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def read(self) -> bytes:
        return self.body


class FakeOpener:
    simple_json = (
        b'{"files":[{"filename":"upstream-1.0-py3-none-any.whl",'
        b'"url":"https://files.example/upstream-1.0-py3-none-any.whl"}]}'
    )
    wheel = b"upstream-wheel"

    def open(self, request: Any, timeout: int) -> FakeResponse:
        if request.full_url.endswith("/simple/demo-package/"):
            assert request.get_header("Accept") == "application/vnd.pypi.simple.v1+html, text/html;q=0.9"
            body = (
                '<!doctype html><html><body class="simple">'
                f'<a href="https://files.example/{STABLE_WHEEL}#sha256={STABLE_HASH}" '
                f'data-requires-python="&gt;=3.11">{STABLE_WHEEL}</a>'
                f'<a href="https://files.example/{YANKED_WHEEL}#sha256={YANKED_HASH}" '
                f'data-yanked="Broken &amp; withdrawn" data-core-metadata="sha256=123">{YANKED_WHEEL}</a>'
                '</body></html>'
            ).encode()
            return FakeResponse(body, "application/vnd.pypi.simple.v1+html", "256")
        if request.full_url.endswith("/simple/offline/"):
            raise urllib.error.URLError("offline fixture")
        if request.full_url.endswith("/simple/upstream/"):
            return FakeResponse(
                self.simple_json,
                "application/vnd.pypi.simple.v1+json",
                "1234",
            )
        if request.full_url.endswith("/packages/upstream.whl"):
            return FakeResponse(
                self.wheel,
                "application/octet-stream",
                str(len(self.wheel)),
            )
        if request.full_url.endswith("/packages/missing.whl"):
            raise urllib.error.HTTPError(
                request.full_url,
                404,
                "missing",
                {"Content-Type": "text/plain"},
                io.BytesIO(b"not found"),
            )
        raise AssertionError(f"unexpected upstream URL: {request.full_url}")


class QuietHandler(PROXY.Handler):
    def log_message(self, fmt: str, *args) -> None:
        pass

    def _opener(self) -> Any:
        return FakeOpener()


def run_cache_proxy(wheelhouse, ready, accepted, retiring):
    class SlowWheelHandler(PROXY.Handler):
        def _write_body(self, data):
            # Pace this fixture's real response beyond the old five-second drain.
            if self.path == "/cached.whl":
                for offset in range(0, len(data), 2):
                    if offset:
                        time.sleep(1)
                    super()._write_body(data[offset:offset + 2])
            else:
                super()._write_body(data)

    class ObservedServer(PROXY.WheelProxyServer):
        def server_close(self):
            retiring.set()
            super().server_close()

        def server_activate(self):
            super().server_activate()
            ready.send(self.server_port)
            ready.close()

        def verify_request(self, request, client_address):
            valid = super().verify_request(request, client_address)
            if valid:
                accepted.set()
            return valid

    PROXY.WheelProxyServer = ObservedServer
    PROXY.Handler = SlowWheelHandler
    sys.argv = [str(SCRIPT), "--wheelhouse", str(wheelhouse), "--port", "0", "--wheel-arch", "x86_64"]
    PROXY.main()


@unittest.skipUnless(os.name == "posix", "renames a directory in use")
class CacheLifetimeTest(unittest.TestCase):
    def test_endpoint_reader_bounds_input_and_rejects_special_files(self):
        with tempfile.TemporaryDirectory() as root:
            record = Path(root) / "endpoint"
            record.write_bytes(b"123 65535\n")
            self.assertEqual("123 65535", PROXY.read_endpoint(str(record), True))
            for malformed in (b"123 65536\n", b"1 8\nignored", b"1 8\n" + b"x" * 1024):
                record.write_bytes(malformed)
                with self.assertRaises(ValueError):
                    PROXY.read_endpoint(str(record), True)
            record.write_bytes(b"123\n")
            self.assertEqual("123", PROXY.read_endpoint(str(record), False))
            alias = Path(root) / "alias"
            alias.symlink_to(record)
            with self.assertRaises(OSError):
                PROXY.read_endpoint(str(alias), False)
            alias.unlink()
            os.link(record, alias)
            with self.assertRaises(ValueError):
                PROXY.read_endpoint(str(alias), False)
            alias.unlink()
            os.mkfifo(alias)
            # A blocking open on a FIFO with no producer must fail this test promptly.
            result = subprocess.run([sys.executable, "-B", "-c",
                                     'import runpy,sys; runpy.run_path(sys.argv[1])["read_endpoint"](sys.argv[2], True)',
                                     str(SCRIPT), str(alias)], capture_output=True, timeout=4)
            self.assertNotEqual(0, result.returncode)
            self.assertIn(b"singly linked", result.stderr)

    def test_endpoint_accepts_only_a_regular_file_with_one_link(self):
        with tempfile.TemporaryDirectory() as root:
            record = Path(root) / "record"
            with open(record, "a+", opener=PROXY.open_endpoint):
                pass
            alias = Path(root) / "alias"
            alias.symlink_to(record)
            with self.assertRaises(OSError):
                open(alias, "a+", opener=PROXY.open_endpoint).close()
            alias.unlink()
            os.link(record, alias)
            with self.assertRaisesRegex(ValueError, "singly linked"):
                open(record, "a+", opener=PROXY.open_endpoint).close()

    def test_accepted_request_reads_original_directory_after_cache_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            cache = Path(root) / "wheels"
            cache.mkdir()
            (cache / "cached.whl").write_bytes(b"original wheel")
            ctx = multiprocessing.get_context("spawn")
            ready, sender = ctx.Pipe(duplex=False)
            accepted = ctx.Event()
            retiring = ctx.Event()
            process = ctx.Process(target=run_cache_proxy, args=(cache, sender, accepted, retiring))
            process.start()
            sender.close()
            try:
                self.assertTrue(ready.poll(10), "proxy did not start")
                address = ("127.0.0.1", ready.recv())
                with socket.create_connection(address, timeout=10) as connection:
                    self.assertTrue(accepted.wait(10), "proxy did not accept the download socket")
                    accepted.clear()
                    with socket.create_connection(address, timeout=10):
                        self.assertTrue(accepted.wait(10), "proxy did not accept the idle socket")
                        cache.rename(Path(root) / "retired")
                        cache.mkdir()
                        (cache / "cached.whl").write_bytes(b"replacement wheel")
                        self.assertTrue(retiring.wait(10), "proxy did not retire its listener")
                        started = time.monotonic()
                        connection.sendall(b"GET /cached.whl HTTP/1.0\r\nHost: localhost\r\n\r\n")
                        with connection.makefile("rb") as stream:
                            headers, _, body = stream.read().partition(b"\r\n\r\n")
                        self.assertIn(b" 200 ", headers.splitlines()[0])
                        self.assertEqual(b"original wheel", body)
                        self.assertGreater(time.monotonic() - started, 5)
                        process.join(12)
                self.assertEqual(0, process.exitcode)
            finally:
                ready.close()
                if process.is_alive():
                    process.terminate()
                process.join(10)
                process.close()


class WheelPayloadTest(unittest.TestCase):
    def test_crcmod_checks_extension_bytes_for_the_selected_architecture(self):
        with tempfile.TemporaryDirectory() as directory:
            wheel = Path(directory) / "crcmod-1.7-cp311-cp311-linux_x86_64.whl"
            handler = object.__new__(PROXY.Handler)
            handler.wheelhouse, handler.wheel_arch = wheel.parent, "x86_64"
            for machine, accepted in ((183, False), (62, True)):
                with self.subTest(machine=machine), zipfile.ZipFile(wheel, "w") as archive:
                    header = bytes.fromhex("7f454c46020101").ljust(16, bytes(1))
                    archive.writestr("crcmod/_crcfunext.so", header + bytes((3, 0, machine, 0)))
                self.assertEqual(PROXY.compatible_crcmod_payload(wheel, "x86_64"), accepted)
                self.assertEqual(handler._local_wheels("crcmod"), [wheel] if accepted else [])
                self.assertEqual(handler._local_file("/" + wheel.name), wheel if accepted else None)
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("crcmod/_crcfunpy.py", "# pure Python fallback")
            self.assertTrue(PROXY.compatible_crcmod_payload(wheel, "x86_64"))


class LocalHeadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.wheelhouse = Path(self.temp_dir.name)
        package_dir = self.wheelhouse / "simple" / "demo-package"
        package_dir.mkdir(parents=True)
        self.wheel = package_dir / "demo_package-1.0-py3-none-any.whl"
        self.wheel.write_bytes(b"fixture-wheel")

        QuietHandler.wheelhouse = self.wheelhouse
        QuietHandler.wheel_arch = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp_dir.cleanup()

    def request(
        self, method: str, path: str
    ) -> tuple[int, dict[str, str], bytes]:
        with socket.create_connection(self.server.server_address) as connection:
            connection.sendall(
                f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode()
            )
            chunks = []
            while chunk := connection.recv(65536):
                chunks.append(chunk)

        head, separator, body = b"".join(chunks).partition(b"\r\n\r\n")
        self.assertEqual(b"\r\n\r\n", separator)
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        headers = {
            name.lower(): value.strip()
            for name, value in (line.split(":", 1) for line in lines[1:])
        }
        return status, headers, body

    def assert_head_matches_get(self, path: str) -> bytes:
        get_status, get_headers, get_body = self.request("GET", path)
        head_status, head_headers, head_body = self.request("HEAD", path)
        self.assertEqual(200, get_status)
        self.assertEqual(get_status, head_status)
        self.assertEqual(get_headers["content-type"], head_headers["content-type"])
        self.assertEqual(len(get_body), int(get_headers["content-length"]))
        self.assertEqual(
            get_headers["content-length"], head_headers["content-length"]
        )
        self.assertEqual(b"", head_body)
        return get_body

    def test_only_bound_proxy_publishes_its_pid(self) -> None:
        # The first available loopback port is private to this test.
        with socket.socket() as free_port:
            free_port.bind(("127.0.0.1", 0))
            port = free_port.getsockname()[1]
        pid_file = self.wheelhouse / f".pypi-proxy-{port}.pid"
        argv = [sys.executable, str(SCRIPT), "--wheelhouse", str(self.wheelhouse), "--port", str(port)]
        with subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as winner:
            try:
                deadline = time.monotonic() + 5
                while not pid_file.is_file() and time.monotonic() < deadline and winner.poll() is None:
                    time.sleep(0.02)
                self.assertEqual(int(pid_file.read_text()), winner.pid)
                loser = subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                self.assertNotEqual(loser.returncode, 0)
                self.assertEqual(int(pid_file.read_text()), winner.pid)
            finally:
                winner.terminate()
                winner.wait(timeout=5)

    def test_head_matches_local_get_responses(self) -> None:
        root_body = self.assert_head_matches_get("/simple/")
        self.assertIn(b"demo-package/", root_body)

        package_body = self.assert_head_matches_get("/simple/demo-package/")
        self.assertIn(self.wheel.name.encode(), package_body)

        wheel_body = self.assert_head_matches_get(
            f"/simple/demo-package/{self.wheel.name}"
        )
        self.assertEqual(b"fixture-wheel", wheel_body)

    def test_runtime_log_is_excluded_from_local_downloads(self) -> None:
        filename = ".pypi-proxy.log"
        (self.wheelhouse / filename).write_text("fixture log")
        handler = object.__new__(QuietHandler)
        self.assertIsNone(handler._local_file("/" + filename))
        self.assertEqual(self.wheel, handler._local_file("/simple/demo-package/" + self.wheel.name))

    def test_scoped_cache_includes_upstream_versions_and_abis(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        self.wheel.unlink()
        for local_tag in ("cp310-cp310-manylinux2014_x86_64", "cp311-cp311-manylinux2014_x86_64"):
            with self.subTest(local_tag=local_tag):
                local = self.wheel.with_name(f"demo_package-1.0-{local_tag}.whl")
                local.write_bytes(b"cached wheel")
                body = self.assert_head_matches_get("/simple/demo-package/")
                local.unlink()
                self.assertIn(local.name.encode(), body)
                self.assertIn(b"demo_package-2.0-cp311-cp311-manylinux2014_x86_64.whl", body)

    def test_scoped_cache_serves_identical_wheels_with_upstream_constraints(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        self.wheel.with_name(STABLE_WHEEL).write_bytes(STABLE_BYTES)
        self.wheel.with_name(YANKED_WHEEL).write_bytes(YANKED_BYTES)
        body = self.assert_head_matches_get("/simple/demo-package/")
        local = "/simple/demo-package/"
        self.assertIn(b'<body class="simple">\n<a href="/simple/demo-package/', body)
        stable = f'href="{local}{STABLE_WHEEL}#sha256={STABLE_HASH}" data-requires-python="&gt;=3.11"'
        withdrawn = f'href="{local}{YANKED_WHEEL}#sha256={YANKED_HASH}" data-yanked="Broken &amp; withdrawn"'
        self.assertIn(stable.encode(), body)
        self.assertIn(withdrawn.encode(), body)
        self.assertNotIn(b'data-core-metadata="sha256=123"', body)
        self.assertNotIn(b"https://files.example/", body)
        self.assertEqual(STABLE_BYTES, self.assert_head_matches_get(local + STABLE_WHEEL))
        self.assertEqual(YANKED_BYTES, self.assert_head_matches_get(local + YANKED_WHEEL))

    def test_unchanged_wheel_is_hashed_once_and_changed_bytes_are_rechecked(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        wheel = self.wheel.with_name(STABLE_WHEEL)
        wheel.write_bytes(STABLE_BYTES)
        locally_served = f'href="/simple/demo-package/{STABLE_WHEEL}#sha256={STABLE_HASH}"'.encode()
        with patch.object(PROXY.hashlib, "sha256", wraps=hashlib.sha256) as hashed:
            self.assertIn(locally_served, self.assert_head_matches_get("/simple/demo-package/"))
            self.assertEqual(hashed.call_count, 1)
            times = wheel.stat()
            wheel.write_bytes(b"x" * len(STABLE_BYTES))
            os.utime(wheel, ns=(times.st_atime_ns, times.st_mtime_ns))
            self.assertNotIn(locally_served, self.assert_head_matches_get("/simple/demo-package/"))
            self.assertEqual(hashed.call_count, 2)
            replacement = wheel.with_suffix(".tmp")
            replacement.write_bytes(STABLE_BYTES)
            os.utime(replacement, ns=(times.st_atime_ns, times.st_mtime_ns))
            replacement.replace(wheel)
            self.assertIn(locally_served, self.assert_head_matches_get("/simple/demo-package/"))
            self.assertEqual(hashed.call_count, 3)

    def test_scoped_cache_does_not_replace_wheel_with_wrong_digest(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        self.wheel.with_name(YANKED_WHEEL).write_bytes(b"corrupted download")
        body = self.assert_head_matches_get("/simple/demo-package/")
        self.assertIn(f'https://files.example/{YANKED_WHEEL}#sha256={YANKED_HASH}'.encode(), body)
        self.assertIn(b'data-core-metadata="sha256=123"', body)
        self.assertNotIn(f'href="/simple/demo-package/{YANKED_WHEEL}'.encode(), body)

    def test_index_links_to_the_compatible_copy_with_a_duplicate_filename(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        selected = self.wheelhouse / "crcmod-1.7+local-cp311-cp311-linux_x86_64.whl"
        stale = self.wheelhouse / "simple/crcmod" / selected.name
        stale.parent.mkdir()
        for wheel, machine in ((selected, 62), (stale, 183)):
            with zipfile.ZipFile(wheel, "w") as archive:
                header = bytes.fromhex("7f454c46020101").ljust(16, bytes(1))
                archive.writestr("crcmod/_crcfunext.so", header + bytes((3, 0, machine, 0)))
        url = "/" + quote(selected.name)
        for upstream in ("<html><body></body></html>", ""):
            with self.subTest(upstream=bool(upstream)), patch.object(QuietHandler, "_fetch_simple_html", return_value=upstream):
                body = self.assert_head_matches_get("/simple/crcmod/")
                self.assertIn(f'href="{url}"'.encode(), body)
                self.assertEqual(selected.read_bytes(), self.assert_head_matches_get(url))

    def test_scoped_cache_serves_local_wheels_while_offline(self) -> None:
        QuietHandler.wheel_arch = "x86_64"
        wheel = self.wheelhouse / "offline-1.0-py3-none-any.whl"
        wheel.write_bytes(b"cached universal wheel")
        body = self.assert_head_matches_get("/simple/offline/")
        self.assertIn(wheel.name.encode(), body)

    def test_head_matches_rewritten_upstream_index(self) -> None:
        body = self.assert_head_matches_get("/simple/upstream/")
        self.assertIn(b"upstream-1.0-py3-none-any.whl", body)
        self.assertNotEqual(1234, len(body))

    def test_head_matches_successful_upstream_proxy(self) -> None:
        body = self.assert_head_matches_get("/packages/upstream.whl")
        self.assertEqual(FakeOpener.wheel, body)

    def test_head_omits_unknown_upstream_error_length_and_body(self) -> None:
        get_status, get_headers, get_body = self.request(
            "GET", "/packages/missing.whl"
        )
        head_status, head_headers, head_body = self.request(
            "HEAD", "/packages/missing.whl"
        )

        self.assertEqual(404, get_status)
        self.assertEqual(get_status, head_status)
        self.assertEqual(get_headers["content-type"], head_headers["content-type"])
        self.assertEqual(b"not found", get_body)
        self.assertEqual(str(len(get_body)), get_headers["content-length"])
        self.assertNotIn("content-length", head_headers)
        self.assertEqual(b"", head_body)


if __name__ == "__main__":
    unittest.main()
