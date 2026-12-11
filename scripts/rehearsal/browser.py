"""Launch an installed app and read startup tabs through Chromium's private pipe."""

import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

from fixture import API_HOST, ASSET_HOST


class BrowserError(RuntimeError):
    pass


class DevToolsError(BrowserError):
    pass


PIPE_LAUNCHER = """
import os, sys
read_fd, write_fd = map(int, sys.argv[1:3])
os.dup2(read_fd, 3)
os.dup2(write_fd, 4)
os.close(read_fd)
os.close(write_fd)
os.execv(sys.argv[3], sys.argv[3:])
"""


class Pipe:
    def __init__(self, writer, reader):
        self.writer, self.reader = writer, reader
        self.sequence = 0
        self.buffer = bytearray()
        os.set_blocking(writer, False)

    def call(self, method, params=None, *, session=None, timeout=4):
        self.sequence += 1
        request = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            request["sessionId"] = session
        pending = memoryview(json.dumps(request).encode() + b"\0")
        end = time.monotonic() + timeout
        while pending:
            remaining = end - time.monotonic()
            if remaining <= 0 or not select.select([], [self.writer], [], remaining)[1]:
                raise BrowserError(f"{method}: pipe write timed out")
            pending = pending[os.write(self.writer, pending):]
        while True:
            boundary = self.buffer.find(b"\0")
            if boundary >= 0:
                reply = json.loads(self.buffer[:boundary])
                del self.buffer[:boundary + 1]
                if reply.get("id") == self.sequence:
                    if "error" in reply:
                        raise DevToolsError(f"{method}: DevTools returned an error")
                    return reply.get("result", {})
                continue
            remaining = end - time.monotonic()
            if remaining <= 0 or not select.select([self.reader], [], [], remaining)[0]:
                raise BrowserError(f"{method}: pipe read timed out")
            chunk = os.read(self.reader, 65536)
            if not chunk:
                raise EOFError(f"{method}: DevTools pipe closed")
            self.buffer.extend(chunk)
            if len(self.buffer) > 1024 * 1024:
                raise BrowserError("DevTools frame exceeded the size limit")

    def page(self, url, *, timeout):
        end = time.monotonic() + timeout
        while (remaining := end - time.monotonic()) > 0:
            for target in self.call("Target.getTargets", timeout=min(4, remaining))["targetInfos"]:
                if target["type"] == "page" and target["url"] == url:
                    return self.call("Target.attachToTarget", {
                        "targetId": target["targetId"], "flatten": True,
                    }, timeout=min(4, end - time.monotonic()))["sessionId"]
            time.sleep(max(0, min(0.25, end - time.monotonic())))
        raise BrowserError("Expected offline startup tab was never observed")

    def read(self, session, expression, *, timeout=4):
        result = self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        }, session=session, timeout=timeout)
        if "exceptionDetails" in result:
            raise BrowserError("Startup tab read failed")
        return result["result"].get("value")


def _group_exists(process):
    process.poll()
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_group(process, seconds):
    end = time.monotonic() + seconds
    while _group_exists(process):
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def _stop(process, pipe):
    if pipe and process.poll() is None:
        try:
            pipe.call("Browser.close", timeout=2)
        except (BrowserError, EOFError, BrokenPipeError):
            pass
    if _wait_group(process, 6):
        return process.returncode
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return process.wait(timeout=2)
        if _wait_group(process, 3):
            return process.returncode
    raise BrowserError("Private browser process group survived cleanup")


def _filtered_diagnostics(raw):
    patterns = {
        "sandbox_or_helper": rb"sandbox|mach rendezvous|operation not permitted",
        "chrome_scheme": rb"allow-chrome-scheme-url|chrome scheme",
        "tls": rb"ssl_client_socket|certificate|err_cert_",
        "network": rb"err_name_not_resolved|err_connection|network service",
        "window_or_gpu": rb"window server|nswindow|gpu_process",
        "crash": rb"fatal:|nsinternalinconsistencyexception|sigtrap|crashpad",
    }
    with raw.open("rb") as stream:
        stream.seek(max(0, raw.stat().st_size - 128 * 1024))
        tail = stream.read().lower()
    return [name for name, pattern in patterns.items() if re.search(pattern, tail)]


@contextmanager
def launch(
    executable, work, env, urls, diagnostics, *, headless=False, endpoint=None, allow_loopback=False,
) -> Iterator[tuple[Pipe, subprocess.Popen[bytes]]]:
    rules = "MAP * ~NOTFOUND"
    if allow_loopback:
        rules = f"EXCLUDE 127.0.0.1, {rules}"
    flags = []
    if endpoint:
        port, pin = endpoint
        rules = f"MAP {API_HOST} 127.0.0.1:{port}, MAP {ASSET_HOST} 127.0.0.1:{port}, {rules}"
        flags.append(f"--ignore-certificate-errors-spki-list={pin}")
    if headless:
        # The headless startup argument must be able to open the About URL.
        flags += ["--headless", "--allow-chrome-scheme-url"]
    flags += [
        "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
        "--disable-component-update", "--disable-sync", "--disable-quic", "--disable-gpu",
        "--disable-breakpad", "--disable-extensions", "--no-proxy-server", "--use-mock-keychain",
        "--remote-debugging-pipe", "--enable-logging=stderr", "--lang=en-US",
        f"--user-data-dir={work / 'profile'}", f"--host-resolver-rules={rules}",
    ]
    diagnostics["mode"] = "headless" if headless else "window"
    diagnostics["fixture_mapped"] = endpoint is not None
    raw = work / "private-browser.log"
    descriptors = []
    process = None
    pipe = None
    finished = False
    try:
        incoming, writer = os.pipe()
        descriptors += [incoming, writer]
        reader, outgoing = os.pipe()
        descriptors += [reader, outgoing]
        child_read = fcntl.fcntl(incoming, fcntl.F_DUPFD_CLOEXEC, 5)
        descriptors.append(child_read)
        child_write = fcntl.fcntl(outgoing, fcntl.F_DUPFD_CLOEXEC, 5)
        descriptors.append(child_write)
        with raw.open("wb") as log:
            process = subprocess.Popen([
                sys.executable, "-I", "-B", "-S", "-c", PIPE_LAUNCHER,
                str(child_read), str(child_write), executable, *flags, *urls,
            ], cwd=work, env={**env, "MAC_CHROMIUM_TMPDIR": "tmp"},
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                pass_fds=(child_read, child_write), start_new_session=True)
        for descriptor in (incoming, outgoing, child_read, child_write):
            os.close(descriptor)
            descriptors.remove(descriptor)
        pipe = Pipe(writer, reader)
        diagnostics["main_process_pid"] = process.pid
        yield pipe, process
        finished = True
    finally:
        try:
            if process:
                try:
                    diagnostics["exit_code"] = _stop(process, pipe)
                finally:
                    if _group_exists(process):
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait(timeout=3)
                if finished and diagnostics["exit_code"] != 0:
                    raise BrowserError("Browser did not exit cleanly")
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
            if raw.exists():
                diagnostics["log_indicators"] = _filtered_diagnostics(raw)
                raw.unlink()
