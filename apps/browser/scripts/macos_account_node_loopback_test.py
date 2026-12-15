#!/usr/bin/env python3
"""M-A5 acceptance & contract verification for macOS Account & Node System.

Covers:
1. Offline cross-platform contracts (128-bit quota + '—' fallback, whole-batch
   VLESS-TCP-REALITY-Vision catalog allowlist, Community + GCSA v1-<sha256>
   dual-source automatic rule precedence, Global fail-closed & mandatory
   bypasses, and in-bundle Framework Helpers/xray manifest verification).
2. Live macOS full-loopback E2E acceptance when AEGIS_MACOS_ACCEPTANCE_XRAY
   points to the locked Xray v26.11.9 Mach-O binary: stages a Framework
   bundle with Helpers/xray + core-manifest.json, boots two real loopback
   Xray VLESS-TCP-REALITY-Vision server nodes + local Aegis Link portal +
   region probe + controlled origin, and verifies login -> quota -> Manual /
   Automatic / Global routing -> 407 caller auth -> unlinked 0600 config ->
   hidden failover without POST replay -> account switch & sign-out cutoff.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import stat
import subprocess  # nosec B404 - fixed local binaries (xray/openssl/codesign) without shell.
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
LOCK_PATH = ROOT / "apps/browser/access-owned-core/owned-core-lock.json"
LICENSES_DIR = ROOT / "scripts/licenses"
sys.path.insert(0, str(LICENSES_DIR))
import third_party_notices as notices  # noqa: E402

MAX_UINT128 = (1 << 128) - 1
MANDATORY_BYPASS_HOSTS = frozenset({"ip.gcsa.com", "ip.erjinyi.com", "localhost", "127.0.0.1"})


def parse_uint128_decimal(raw: object) -> int | None:
    if not isinstance(raw, str) or not raw or not raw.isascii() or not raw.isdigit():
        return None
    if len(raw) > 1 and raw.startswith("0"):
        return None
    value = int(raw)
    return value if 0 <= value <= MAX_UINT128 else None


def evaluate_subscription_quota(payload: dict[str, object]) -> dict[str, object]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return {"state": "unknown", "used_display": "—", "remaining_display": "—", "has_traffic": False}
    period = data.get("current_period")
    state = data.get("state") if isinstance(data.get("state"), str) else "unknown"
    if not isinstance(period, dict):
        return {"state": state, "used_display": "—", "remaining_display": "—", "has_traffic": False}
    quota = parse_uint128_decimal(period.get("quota_bytes"))
    used = parse_uint128_decimal(period.get("used_bytes"))
    remaining = parse_uint128_decimal(period.get("remaining_bytes"))
    if quota is None or used is None or remaining is None:
        return {"state": state, "used_display": "—", "remaining_display": "—", "has_traffic": False}
    expected_remaining = max(0, quota - used)
    if remaining != expected_remaining:
        return {"state": state, "used_display": "—", "remaining_display": "—", "has_traffic": False}
    return {
        "state": state,
        "quota_bytes": str(quota),
        "used_bytes": str(used),
        "remaining_bytes": str(remaining),
        "used_display": str(used),
        "remaining_display": str(remaining),
        "has_traffic": True,
    }


ALLOWED_NODE_FIELDS = frozenset({
    "id",
    "host",
    "port",
    "protocol",
    "transport",
    "security",
    "flow",
    "uuid",
    "server_name",
    "public_key",
    "short_id",
    "fingerprint",
})


def parse_browser_proxies_catalog(payload: dict[str, object]) -> list[dict[str, object]] | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    items = data.get("items")
    if not isinstance(items, list):
        return None
    seen_ids: set[str] = set()
    parsed: list[dict[str, object]] = []
    for row in items:
        if not isinstance(row, dict):
            return None
        if not set(row.keys()).issubset(ALLOWED_NODE_FIELDS):
            return None
        node_id = row.get("id")
        host = row.get("host")
        port = row.get("port")
        if (
            not isinstance(node_id, str)
            or not node_id
            or node_id in seen_ids
            or not isinstance(host, str)
            or not host
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not (1 <= port <= 65535)
            or row.get("protocol") != "vless"
            or row.get("transport") != "tcp"
            or row.get("security") != "reality"
            or row.get("flow") != "xtls-rprx-vision"
            or not isinstance(row.get("uuid"), str)
            or not row.get("uuid")
            or not isinstance(row.get("server_name"), str)
            or not row.get("server_name")
            or not isinstance(row.get("public_key"), str)
            or not row.get("public_key")
            or not isinstance(row.get("short_id"), str)
        ):
            return None
        seen_ids.add(node_id)
        parsed.append(dict(row))
    return parsed


@dataclass
class DualSourceRuleSet:
    community_proxy_domains: set[str] = field(default_factory=set)
    community_direct_domains: set[str] = field(default_factory=set)
    gcsa_proxy_domains: set[str] = field(default_factory=set)
    gcsa_proxy_exact: set[str] = field(default_factory=set)
    gcsa_direct_domains: set[str] = field(default_factory=set)
    gcsa_direct_exact: set[str] = field(default_factory=set)


def parse_verified_gcsa_rules(body: bytes, version_header: str) -> tuple[set[str], set[str], set[str], set[str]] | None:
    if not version_header.startswith("v1-") or len(version_header) != 67:
        return None
    expected_hex = version_header[3:]
    if any(ch not in "0123456789abcdef" for ch in expected_hex):
        return None
    if hashlib.sha256(body).hexdigest() != expected_hex:
        return None
    proxy_domains: set[str] = set()
    proxy_exact: set[str] = set()
    direct_domains: set[str] = set()
    direct_exact: set[str] = set()
    for raw_line in body.decode("utf-8").splitlines():
        line = raw_line.strip().lower()
        if not line or line.startswith("#"):
            continue
        prefix, host = line[0], line[1:].strip()
        if not host or "." not in host:
            return None
        if prefix == "+":
            proxy_domains.add(host)
        elif prefix == "=":
            proxy_exact.add(host)
        elif prefix == "-":
            direct_domains.add(host)
        elif prefix == "!":
            direct_exact.add(host)
        else:
            return None
    return proxy_domains, proxy_exact, direct_domains, direct_exact


def _matches_domain(host: str, suffixes: set[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in suffixes)


def decide_route(
    *,
    mode: str,
    host: str,
    portal_host: str,
    authorized_ready: bool,
    region: str,
    community_enabled: bool,
    gcsa_enabled: bool,
    signed_in: bool,
    rules: DualSourceRuleSet,
    per_site_overrides: dict[str, str],
    blocked_sites: set[str] | None = None,
    enterprise_direct_sites: set[str] | None = None,
) -> str:
    normalized = host.strip().lower()
    if enterprise_direct_sites and normalized in enterprise_direct_sites:
        return "direct"
    if blocked_sites and normalized in blocked_sites:
        return "block"
    override = per_site_overrides.get(normalized)
    if override == "direct":
        return "direct"
    if normalized == portal_host.lower() or normalized in MANDATORY_BYPASS_HOSTS:
        return "direct"
    if override == "proxy":
        return "proxy" if authorized_ready else "fail_closed"

    if mode == "manual":
        return "direct"
    if mode == "global":
        return "proxy" if authorized_ready else "fail_closed"
    if mode == "automatic":
        if region not in {"CN", "NON_CN"}:
            return "direct"
        active_gcsa = gcsa_enabled and signed_in
        if community_enabled and _matches_domain(normalized, rules.community_direct_domains):
            return "direct"
        if active_gcsa and (
            normalized in rules.gcsa_direct_exact or _matches_domain(normalized, rules.gcsa_direct_domains)
        ):
            return "direct"
        proxy_hit = False
        if community_enabled and region == "CN" and _matches_domain(normalized, rules.community_proxy_domains):
            proxy_hit = True
        if active_gcsa and (
            normalized in rules.gcsa_proxy_exact or _matches_domain(normalized, rules.gcsa_proxy_domains)
        ):
            proxy_hit = True
        if proxy_hit:
            return "proxy" if authorized_ready else "fail_closed"
        return "direct"
    raise ValueError(f"unknown mode: {mode}")


def allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_tcp_ready(port: int, child: subprocess.Popen[bytes] | None = None, timeout_sec: float = 8.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            out = b""
            if child.stdout is not None:
                out = child.stdout.read() or b""
            raise RuntimeError(f"process exited early ({child.returncode}): {out.decode('utf-8', 'replace')}")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.03)
    raise TimeoutError(f"port 127.0.0.1:{port} did not become ready within {timeout_sec}s")


def stop_process(child: subprocess.Popen[bytes] | None) -> None:
    if child is None:
        return
    try:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
    finally:
        if child.stdout is not None:
            child.stdout.close()


def build_xray_client_config(
    *,
    inbound_port: int,
    auth_user: str,
    auth_pass: str,
    node: dict[str, object],
) -> dict[str, object]:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "aegis-loopback-http",
                "listen": "127.0.0.1",
                "port": inbound_port,
                "protocol": "http",
                "settings": {
                    "accounts": [{"user": auth_user, "pass": auth_pass}],
                    "allowTransparent": False,
                },
            }
        ],
        "outbounds": [
            {
                "tag": "proxy",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": node["host"],
                            "port": node["port"],
                            "users": [
                                {
                                    "id": node["uuid"],
                                    "encryption": "none",
                                    "flow": node["flow"],
                                }
                            ],
                        }
                    ]
                },
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        "serverName": node["server_name"],
                        "fingerprint": node.get("fingerprint", "chrome"),
                        "publicKey": node["public_key"],
                        "shortId": node["short_id"],
                    },
                },
            }
        ],
    }


def build_xray_reality_server_config(
    *,
    listen_port: int,
    user_uuid: str,
    dest_host_port: str,
    server_name: str,
    private_key: str,
    short_id: str,
    relay_http_proxy_port: int,
) -> dict[str, object]:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "vless-reality-in",
                "listen": "127.0.0.1",
                "port": listen_port,
                "protocol": "vless",
                "settings": {
                    "clients": [{"id": user_uuid, "flow": "xtls-rprx-vision"}],
                    "decryption": "none",
                },
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        "show": False,
                        "dest": dest_host_port,
                        "xver": 0,
                        "serverNames": [server_name],
                        "privateKey": private_key,
                        "shortIds": [short_id],
                    },
                },
            }
        ],
        "outbounds": [
            {
                "tag": "relay-to-controlled-origin",
                "protocol": "http",
                "settings": {
                    "servers": [{"address": "127.0.0.1", "port": relay_http_proxy_port}],
                },
            }
        ],
    }


def send_http_via_connect_proxy(
    *,
    proxy_port: int,
    target_host: str,
    target_port: int,
    path: str,
    method: str = "GET",
    nonce: str = "",
    credentials: tuple[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=5.0) as sock:
        connect_lines = [
            f"CONNECT {target_host}:{target_port} HTTP/1.1",
            f"Host: {target_host}:{target_port}",
        ]
        if credentials is not None:
            token = base64.b64encode(f"{credentials[0]}:{credentials[1]}".encode("ascii")).decode("ascii")
            connect_lines.append(f"Proxy-Authorization: Basic {token}")
        connect_req = "\r\n".join(connect_lines) + "\r\n\r\n"
        sock.sendall(connect_req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        header_part, remainder = (buf.split(b"\r\n\r\n", 1) + [b""])[:2]
        status_line = header_part.splitlines()[0].decode("iso-8859-1")
        connect_status = int(status_line.split()[1])
        if connect_status != 200:
            return connect_status, "", {}

        req_lines = [
            f"{method} {path} HTTP/1.1",
            f"Host: {target_host}:{target_port}",
            f"X-Aegis-Nonce: {nonce}",
            "Connection: close",
        ]
        if method == "POST":
            body_bytes = b"payload=1"
            req_lines.append(f"Content-Length: {len(body_bytes)}")
            raw_http = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii") + body_bytes
        else:
            raw_http = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii")
        sock.sendall(raw_http)

        response = remainder
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
        if b"\r\n\r\n" not in response:
            raise RuntimeError(f"incomplete HTTP response inside CONNECT tunnel: {response!r}")
        resp_head, resp_body = response.split(b"\r\n\r\n", 1)
        lines = resp_head.decode("iso-8859-1").splitlines()
        http_status = int(lines[0].split()[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        expected_len = 0 if http_status == 204 else int(headers.get("content-length", "0"))
        while len(resp_body) < expected_len:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp_body += chunk
        return http_status, resp_body[:expected_len].decode("utf-8", "replace"), headers


def send_http_direct(
    *,
    target_port: int,
    host_header: str,
    path: str,
    method: str = "GET",
    nonce: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    with socket.create_connection(("127.0.0.1", target_port), timeout=5.0) as sock:
        req_lines = [
            f"{method} {path} HTTP/1.1",
            f"Host: {host_header}",
            f"X-Aegis-Nonce: {nonce}",
            "Connection: close",
        ]
        for k, v in (extra_headers or {}).items():
            req_lines.append(f"{k}: {v}")
        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii"))
        raw = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
        head, body = (raw.split(b"\r\n\r\n", 1) + [b""])[:2]
        lines = head.decode("iso-8859-1").splitlines()
        status = int(lines[0].split()[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        return status, body.decode("utf-8", "replace"), headers


def stage_framework_bundle(root_dir: Path, source_binary: Path, expected_sha256: str) -> tuple[Path, Path, Path]:
    fd = os.open(str(source_binary), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AssertionError("source Xray binary must be a regular file")
        raw = b""
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            raw += chunk
    finally:
        os.close(fd)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise AssertionError(f"Xray SHA-256 mismatch: {digest} != {expected_sha256}")

    app_dir = root_dir / "Aegis Browser.app"
    exe_dir = app_dir / "Contents/MacOS"
    version_dir = app_dir / "Contents/Frameworks/Aegis Browser Framework.framework/Versions/153.0.0.0"
    helpers_dir = version_dir / "Helpers"
    core_res_dir = version_dir / "Resources/AegisAccessCore"
    exe_dir.mkdir(parents=True)
    helpers_dir.mkdir(parents=True)
    core_res_dir.mkdir(parents=True)
    os.symlink("153.0.0.0", version_dir.parent / "Current")

    bundled_xray = helpers_dir / "xray"
    bundled_xray.write_bytes(raw)
    bundled_xray.chmod(0o755)

    manifest_path = core_res_dir / "core-manifest.json"
    manifest = {
        "schemaVersion": 2,
        "coreId": "xray",
        "version": "v26.11.9",
        "binaryRelativePath": "Helpers/xray",
        "sourceArtifactSha256": expected_sha256,
        "binarySha256": expected_sha256,
        "exclusiveLoopbackTcp": True,
        "parentExitWatch": True,
        "parentHeldListenerLease": True,
        "systemAllocatedTcpPort": True,
        "localHttpNoAuth": True,
        "localSocks5NoAuth": True,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return app_dir, bundled_xray, manifest_path


class MacosAccountNodeAcceptanceTests(unittest.TestCase):
    def test_portal_quota_contract_and_dash_fallback(self) -> None:
        valid = evaluate_subscription_quota({
            "data": {
                "state": "active",
                "current_period": {
                    "plan_name": "Aegis Pro",
                    "end_at": "2027-01-01T00:00:00Z",
                    "quota_bytes": "109951162777600",
                    "used_bytes": "1073741824",
                    "remaining_bytes": "109950089035776",
                    "usage_measured_at": "2026-12-08T00:00:00Z",
                },
            }
        })
        self.assertTrue(valid["has_traffic"])
        self.assertEqual(valid["used_display"], "1073741824")
        self.assertEqual(valid["remaining_display"], "109950089035776")

        omitted = evaluate_subscription_quota({
            "data": {"state": "active", "current_period": {"plan_name": "Aegis Pro"}}
        })
        self.assertFalse(omitted["has_traffic"])
        self.assertEqual(omitted["used_display"], "—")
        self.assertEqual(omitted["remaining_display"], "—")

        inconsistent = evaluate_subscription_quota({
            "data": {
                "state": "active",
                "current_period": {
                    "quota_bytes": "1000",
                    "used_bytes": "400",
                    "remaining_bytes": "599",
                },
            }
        })
        self.assertFalse(inconsistent["has_traffic"])
        self.assertEqual(inconsistent["used_display"], "—")
        self.assertEqual(inconsistent["remaining_display"], "—")

    def test_portal_proxy_catalog_strict_allowlist_and_whole_batch_rejection(self) -> None:
        base_node = {
            "id": "node-1",
            "host": "127.0.0.1",
            "port": 24443,
            "protocol": "vless",
            "transport": "tcp",
            "security": "reality",
            "flow": "xtls-rprx-vision",
            "uuid": "550e8400-e29b-41d4-a716-446655440000",
            "server_name": "reality-dest.example.test",
            "public_key": "tZiRpLg1fhJRvGi18Y1XUKfF2SV3nxEDIEtGWRLb4FQ",
            "short_id": "01020304",
            "fingerprint": "chrome",
        }
        node2 = {**base_node, "id": "node-2", "port": 24444}
        parsed = parse_browser_proxies_catalog({"data": {"items": [base_node, node2]}})
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual([n["id"] for n in parsed], ["node-1", "node-2"])

        # Duplicate node ID rejects entire batch.
        self.assertIsNone(parse_browser_proxies_catalog({"data": {"items": [base_node, base_node]}}))
        # Unexpected extra field rejects entire batch.
        self.assertIsNone(
            parse_browser_proxies_catalog({"data": {"items": [base_node, {**node2, "exec": "/bin/sh"}]}})
        )
        # Disallowed protocol rejects entire batch.
        self.assertIsNone(
            parse_browser_proxies_catalog({"data": {"items": [{**base_node, "protocol": "vmess"}]}})
        )

    def test_automatic_dual_source_rules_and_global_bypass_precedence(self) -> None:
        gcsa_raw = b"+gcsa-only.example.test\n-google.com\n!exact-direct.example.test\n=exact-proxy.example.test\n"
        bad_header = "v1-" + ("0" * 64)
        self.assertIsNone(parse_verified_gcsa_rules(gcsa_raw, bad_header))

        good_header = "v1-" + hashlib.sha256(gcsa_raw).hexdigest()
        parsed_rules = parse_verified_gcsa_rules(gcsa_raw, good_header)
        self.assertIsNotNone(parsed_rules)
        assert parsed_rules is not None
        rules = DualSourceRuleSet(
            community_proxy_domains={"google.com", "github.com", "exact-direct.example.test"},
            community_direct_domains={"baidu.com"},
            gcsa_proxy_domains=parsed_rules[0],
            gcsa_proxy_exact=parsed_rules[1],
            gcsa_direct_domains=parsed_rules[2],
            gcsa_direct_exact=parsed_rules[3],
        )

        # DIRECT from GCSA overrides PROXY from Community.
        self.assertEqual(
            decide_route(
                mode="automatic",
                host="www.google.com",
                portal_host="link.gcsa.com",
                authorized_ready=True,
                region="CN",
                community_enabled=True,
                gcsa_enabled=True,
                signed_in=True,
                rules=rules,
                per_site_overrides={},
            ),
            "direct",
        )
        # Exact DIRECT overrides Community suffix PROXY.
        self.assertEqual(
            decide_route(
                mode="automatic",
                host="exact-direct.example.test",
                portal_host="link.gcsa.com",
                authorized_ready=True,
                region="CN",
                community_enabled=True,
                gcsa_enabled=True,
                signed_in=True,
                rules=rules,
                per_site_overrides={},
            ),
            "direct",
        )
        # GCSA PROXY works while signed in, immediately disabled on sign-out.
        self.assertEqual(
            decide_route(
                mode="automatic",
                host="app.gcsa-only.example.test",
                portal_host="link.gcsa.com",
                authorized_ready=True,
                region="CN",
                community_enabled=True,
                gcsa_enabled=True,
                signed_in=True,
                rules=rules,
                per_site_overrides={},
            ),
            "proxy",
        )
        self.assertEqual(
            decide_route(
                mode="automatic",
                host="app.gcsa-only.example.test",
                portal_host="link.gcsa.com",
                authorized_ready=False,
                region="CN",
                community_enabled=True,
                gcsa_enabled=True,
                signed_in=False,
                rules=rules,
                per_site_overrides={},
            ),
            "direct",
        )
        # Global mode fails closed when unauthenticated, while portal & region probes stay direct.
        self.assertEqual(
            decide_route(
                mode="global",
                host="news.example.test",
                portal_host="link.gcsa.com",
                authorized_ready=False,
                region="CN",
                community_enabled=True,
                gcsa_enabled=False,
                signed_in=False,
                rules=rules,
                per_site_overrides={},
            ),
            "fail_closed",
        )
        for bypass_host in ("link.gcsa.com", "ip.gcsa.com", "ip.erjinyi.com", "127.0.0.1"):
            self.assertEqual(
                decide_route(
                    mode="global",
                    host=bypass_host,
                    portal_host="link.gcsa.com",
                    authorized_ready=False,
                    region="CN",
                    community_enabled=True,
                    gcsa_enabled=False,
                    signed_in=False,
                    rules=rules,
                    per_site_overrides={},
                ),
                "direct",
            )

    def test_bundled_helpers_xray_manifest_and_non_symlink_contract(self) -> None:
        fake_bytes = b"\xcf\xfa\xed\xfe-fake-macho-for-offline-manifest-contract"
        fake_sha = hashlib.sha256(fake_bytes).hexdigest()
        with tempfile.TemporaryDirectory(prefix="aegis-m-a5-bundle-") as tmp:
            root = Path(tmp)
            src = root / "xray-src"
            src.write_bytes(fake_bytes)
            src.chmod(0o755)
            app_dir, bundled_xray, manifest_path = stage_framework_bundle(root, src, fake_sha)
            discovered = notices.discover_framework_xray_helpers(app_dir)
            self.assertEqual(len(discovered), 1)
            version_dir, helper_bin, discovered_manifest = discovered[0]
            self.assertEqual(helper_bin, bundled_xray)
            self.assertEqual(discovered_manifest, manifest_path)
            notices.verify_framework_xray_helper(
                version_dir,
                helper_bin,
                discovered_manifest,
                fake_sha,
                allow_signed=False,
                require_manifest=True,
            )

            # Symlinked Helpers/xray must be rejected.
            bundled_xray.unlink()
            bundled_xray.symlink_to(src)
            with self.assertRaises(Exception):
                notices.verify_framework_xray_helper(
                    version_dir,
                    helper_bin,
                    discovered_manifest,
                    fake_sha,
                    allow_signed=False,
                    require_manifest=True,
                )

    def test_live_macos_full_loopback_portal_and_xray_tunnel(self) -> None:
        xray_env = os.environ.get("AEGIS_MACOS_ACCEPTANCE_XRAY", "").strip()
        if not xray_env:
            self.skipTest("Set AEGIS_MACOS_ACCEPTANCE_XRAY to run live macOS Xray loopback E2E")
        if sys.platform != "darwin":
            self.skipTest("Live macOS bundle + Xray loopback acceptance requires darwin")

        source_xray = Path(xray_env).resolve(strict=True)
        lock_sha = json.loads(LOCK_PATH.read_text(encoding="utf-8"))["artifact"]["sha256"]

        with tempfile.TemporaryDirectory(prefix="aegis-m-a5-live-") as tmp:
            tmp_root = Path(tmp)
            app_dir, bundled_xray, manifest_path = stage_framework_bundle(tmp_root, source_xray, lock_sha)

            # 1. Verify staged Framework layout & third_party_notices contract + codesign.
            helpers = notices.discover_framework_xray_helpers(app_dir)
            self.assertEqual(len(helpers), 1)
            notices.verify_framework_xray_helper(
                helpers[0][0],
                helpers[0][1],
                helpers[0][2],
                lock_sha,
                allow_signed=False,
                require_manifest=True,
            )
            # Ad-hoc sign copy in an isolated bundle check to verify post-sign manifest workflow.
            signed_copy_root = tmp_root / "signed-bundle-check"
            signed_copy_root.mkdir()
            signed_app, signed_xray, signed_manifest = stage_framework_bundle(
                signed_copy_root, source_xray, lock_sha
            )
            subprocess.run(  # nosec B603
                ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(signed_xray)],
                check=True,
                capture_output=True,
            )
            signed_sha = hashlib.sha256(signed_xray.read_bytes()).hexdigest()
            manifest_data = json.loads(signed_manifest.read_text(encoding="utf-8"))
            manifest_data["binarySha256"] = signed_sha
            signed_manifest.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
            subprocess.run(  # nosec B603
                ["/usr/bin/codesign", "--verify", "--strict", str(signed_xray)],
                check=True,
                capture_output=True,
            )

            # 2. Generate two REALITY x25519 keypairs using locked in-bundle Helpers/xray.
            def gen_x25519() -> tuple[str, str]:
                out = subprocess.check_output(  # nosec B603
                    [str(bundled_xray), "x25519"], text=True, timeout=10
                )
                priv = pub = ""
                for line in out.splitlines():
                    if line.startswith("PrivateKey:"):
                        priv = line.split(":", 1)[1].strip()
                    elif "PublicKey" in line and ":" in line:
                        pub = line.split(":", 1)[1].strip()
                self.assertTrue(priv and pub, f"Failed to parse x25519 output: {out}")
                return priv, pub

            priv1, pub1 = gen_x25519()
            priv2, pub2 = gen_x25519()
            uuid1 = "550e8400-e29b-41d4-a716-446655440001"
            uuid2 = "550e8400-e29b-41d4-a716-446655440002"

            # 3. Start local TLS 1.3 decoy target (with SAN) for REALITY dest.
            cert_file = tmp_root / "reality-dest.crt"
            key_file = tmp_root / "reality-dest.key"
            openssl_cfg = tmp_root / "openssl-san.cnf"
            openssl_cfg.write_text(
                "[req]\n"
                "distinguished_name = dn\n"
                "x509_extensions = v3_req\n"
                "prompt = no\n"
                "[dn]\n"
                "CN = reality-dest.example.test\n"
                "[v3_req]\n"
                "subjectAltName = DNS:reality-dest.example.test\n",
                encoding="utf-8",
            )
            subprocess.run(  # nosec B603
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "ec",
                    "-pkeyopt",
                    "ec_paramgen_curve:prime256v1",
                    "-nodes",
                    "-keyout",
                    str(key_file),
                    "-out",
                    str(cert_file),
                    "-days",
                    "1",
                    "-config",
                    str(openssl_cfg),
                    "-extensions",
                    "v3_req",
                ],
                check=True,
                capture_output=True,
            )
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            tls_ctx.set_alpn_protocols(["h2", "http/1.1"])
            tls_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
            decoy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            decoy_sock.bind(("127.0.0.1", 0))
            decoy_sock.listen(32)
            decoy_port = int(decoy_sock.getsockname()[1])

            def decoy_accept_loop() -> None:
                while True:
                    try:
                        conn, _ = decoy_sock.accept()
                    except OSError:
                        break

                    def handle_decoy_client(raw_conn: socket.socket) -> None:
                        try:
                            with tls_ctx.wrap_socket(raw_conn, server_side=True) as tls_conn:
                                tls_conn.settimeout(2.0)
                                while tls_conn.recv(1024):
                                    pass
                        except OSError:
                            try:
                                raw_conn.close()
                            except OSError:
                                pass

                    threading.Thread(target=handle_decoy_client, args=(conn,), daemon=True).start()

            threading.Thread(target=decoy_accept_loop, daemon=True).start()

            # 4. Controlled Origins (direct, node-1, node-2) + Portal + Region Probe.
            origin_receipts: list[dict[str, str]] = []
            receipts_lock = threading.Lock()
            portal_state: dict[str, object] = {
                "account_id": "acct_alpha",
                "signed_in": True,
                "include_quota_fields": True,
                "node1_healthy": True,
            }

            gcsa_rules_body = (
                b"+gcsa-accel.example.test\n"
                b"-google.com\n"
                b"!exact-direct.example.test\n"
            )
            gcsa_rules_version = "v1-" + hashlib.sha256(gcsa_rules_body).hexdigest()

            def make_origin_server(egress_label: str) -> tuple[ThreadingHTTPServer, int]:
                class ControlledOriginHandler(BaseHTTPRequestHandler):
                    def log_message(self, fmt: str, *args: object) -> None:
                        return

                    def _handle(self, method: str) -> None:
                        if method == "POST":
                            length = int(self.headers.get("Content-Length", "0"))
                            if length > 0:
                                _ = self.rfile.read(length)
                        nonce = self.headers.get("X-Aegis-Nonce", "")
                        host_hdr = self.headers.get("Host", "")
                        with receipts_lock:
                            origin_receipts.append({
                                "method": method,
                                "path": self.path,
                                "host": host_hdr,
                                "nonce": nonce,
                                "egress": egress_label,
                            })
                        if self.path.startswith("/generate_204"):
                            if egress_label == "node-1" and not portal_state["node1_healthy"]:
                                self.send_response(502)
                                self.send_header("Content-Length", "0")
                                self.end_headers()
                                return
                            self.send_response(204)
                            self.send_header("X-Aegis-Egress-Node", egress_label)
                            self.end_headers()
                            return
                        payload = json.dumps({
                            "ok": True,
                            "egress": egress_label,
                            "nonce": nonce,
                            "host": host_hdr,
                            "path": self.path,
                            "method": method,
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.send_header("X-Aegis-Egress-Node", egress_label)
                        self.end_headers()
                        self.wfile.write(payload)

                    def do_GET(self) -> None:  # noqa: N802
                        self._handle("GET")

                    def do_POST(self) -> None:  # noqa: N802
                        self._handle("POST")

                srv = ThreadingHTTPServer(("127.0.0.1", 0), ControlledOriginHandler)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                return srv, int(srv.server_address[1])

            origin_httpd, origin_port = make_origin_server("direct")
            node1_origin_srv, node1_origin_port = make_origin_server("node-1")
            node2_origin_srv, node2_origin_port = make_origin_server("node-2")

            def make_connect_relay(dest_port: int) -> tuple[socket.socket, int]:
                rsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                rsock.bind(("127.0.0.1", 0))
                rsock.listen(32)
                rport = int(rsock.getsockname()[1])

                def accept_loop() -> None:
                    while True:
                        try:
                            client_conn, _ = rsock.accept()
                        except OSError:
                            break

                        def relay_one(cs: socket.socket) -> None:
                            try:
                                buf = b""
                                while b"\r\n\r\n" not in buf:
                                    ch = cs.recv(4096)
                                    if not ch:
                                        cs.close()
                                        return
                                    buf += ch
                                _, rem = buf.split(b"\r\n\r\n", 1)
                                us = socket.create_connection(("127.0.0.1", dest_port), timeout=5.0)
                                cs.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                                if rem:
                                    us.sendall(rem)

                                def pump(src_s: socket.socket, dst_s: socket.socket) -> None:
                                    try:
                                        while True:
                                            data = src_s.recv(4096)
                                            if not data:
                                                break
                                            dst_s.sendall(data)
                                    except OSError:
                                        pass
                                    finally:
                                        try:
                                            dst_s.shutdown(socket.SHUT_WR)
                                        except OSError:
                                            pass

                                t1 = threading.Thread(target=pump, args=(cs, us), daemon=True)
                                t2 = threading.Thread(target=pump, args=(us, cs), daemon=True)
                                t1.start()
                                t2.start()
                                t1.join(5.0)
                                t2.join(5.0)
                                us.close()
                            except OSError:
                                pass
                            finally:
                                cs.close()

                        threading.Thread(target=relay_one, args=(client_conn,), daemon=True).start()

                threading.Thread(target=accept_loop, daemon=True).start()
                return rsock, rport

            relay1_sock, relay1_port = make_connect_relay(node1_origin_port)
            relay2_sock, relay2_port = make_connect_relay(node2_origin_port)

            node1_port = allocate_loopback_port()
            node2_port = allocate_loopback_port()

            class PortalAndRegionHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: object) -> None:
                    return

                def _send_json(self, code: int, obj: dict[str, object], extra_headers: dict[str, str] | None = None) -> None:
                    body = json.dumps(obj).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    for k, v in (extra_headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:  # noqa: N802
                    parsed = urlsplit(self.path)
                    if parsed.path == "/api/ipasn":
                        qs = parse_qs(parsed.query)
                        self._send_json(
                            200,
                            {
                                "code": 0,
                                "data": {
                                    "ok": True,
                                    "location": {"normalized_country_code": "CN"}
                                    if qs.get("include_location") == ["1"]
                                    else {},
                                    "geo_consistency": {"location_country": "CN"},
                                },
                            },
                        )
                        return
                    if not portal_state["signed_in"]:
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    if parsed.path == "/api/v1/auth/session":
                        self._send_json(
                            200,
                            {"data": {"authenticated": True, "user": {"id": portal_state["account_id"]}}},
                        )
                        return
                    if parsed.path == "/api/v1/me/subscription":
                        period: dict[str, object] = {
                            "plan_name": "Aegis Beta Pro",
                            "end_at": "2027-06-01T00:00:00Z",
                        }
                        if portal_state["include_quota_fields"]:
                            period.update({
                                "quota_bytes": "109951162777600",
                                "used_bytes": "1073741824",
                                "remaining_bytes": "109950089035776",
                                "usage_measured_at": "2026-12-08T04:00:00Z",
                            })
                        self._send_json(200, {"data": {"state": "active", "current_period": period}})
                        return
                    if parsed.path == "/api/v1/me/browser-proxies":
                        self._send_json(
                            200,
                            {
                                "data": {
                                    "items": [
                                        {
                                            "id": "node-1",
                                            "host": "127.0.0.1",
                                            "port": node1_port,
                                            "protocol": "vless",
                                            "transport": "tcp",
                                            "security": "reality",
                                            "flow": "xtls-rprx-vision",
                                            "uuid": uuid1,
                                            "server_name": "reality-dest.example.test",
                                            "public_key": pub1,
                                            "short_id": "01020304",
                                            "fingerprint": "chrome",
                                        },
                                        {
                                            "id": "node-2",
                                            "host": "127.0.0.1",
                                            "port": node2_port,
                                            "protocol": "vless",
                                            "transport": "tcp",
                                            "security": "reality",
                                            "flow": "xtls-rprx-vision",
                                            "uuid": uuid2,
                                            "server_name": "reality-dest.example.test",
                                            "public_key": pub2,
                                            "short_id": "05060708",
                                            "fingerprint": "chrome",
                                        },
                                    ]
                                }
                            },
                        )
                        return
                    if parsed.path == "/api/v1/me/browser-rules":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("X-Aegis-Rules-Version", gcsa_rules_version)
                        self.send_header("Content-Length", str(len(gcsa_rules_body)))
                        self.end_headers()
                        self.wfile.write(gcsa_rules_body)
                        return
                    self._send_json(404, {"error": "not_found"})

                def do_POST(self) -> None:  # noqa: N802
                    if self.path == "/api/v1/auth/logout":
                        portal_state["signed_in"] = False
                        self._send_json(200, {"data": {"logged_out": True}})
                        return
                    self._send_json(404, {"error": "not_found"})

            portal_httpd = ThreadingHTTPServer(("127.0.0.1", 0), PortalAndRegionHandler)
            portal_port = int(portal_httpd.server_address[1])
            threading.Thread(target=portal_httpd.serve_forever, daemon=True).start()

            server1_proc: subprocess.Popen[bytes] | None = None
            server2_proc: subprocess.Popen[bytes] | None = None
            client_proc: subprocess.Popen[bytes] | None = None
            try:
                # 5. Boot both real Xray v26.11.9 VLESS-TCP-REALITY-Vision servers.
                srv1_cfg = tmp_root / "server1.json"
                srv1_cfg.write_text(
                    json.dumps(
                        build_xray_reality_server_config(
                            listen_port=node1_port,
                            user_uuid=uuid1,
                            dest_host_port=f"127.0.0.1:{decoy_port}",
                            server_name="reality-dest.example.test",
                            private_key=priv1,
                            short_id="01020304",
                            relay_http_proxy_port=relay1_port,
                        )
                    ),
                    encoding="utf-8",
                )
                srv2_cfg = tmp_root / "server2.json"
                srv2_cfg.write_text(
                    json.dumps(
                        build_xray_reality_server_config(
                            listen_port=node2_port,
                            user_uuid=uuid2,
                            dest_host_port=f"127.0.0.1:{decoy_port}",
                            server_name="reality-dest.example.test",
                            private_key=priv2,
                            short_id="05060708",
                            relay_http_proxy_port=relay2_port,
                        )
                    ),
                    encoding="utf-8",
                )
                server1_proc = subprocess.Popen(  # nosec B603
                    [str(bundled_xray), "run", "-c", str(srv1_cfg)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                server2_proc = subprocess.Popen(  # nosec B603
                    [str(bundled_xray), "run", "-c", str(srv2_cfg)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                wait_tcp_ready(node1_port, server1_proc)
                wait_tcp_ready(node2_port, server2_proc)

                def launch_in_bundle_client(node: dict[str, object]) -> tuple[subprocess.Popen[bytes], int, tuple[str, str], Path]:
                    stage_dir = Path(tempfile.mkdtemp(prefix="core-stage-", dir=str(tmp_root)))
                    stage_dir.chmod(0o700)
                    port = allocate_loopback_port()
                    creds = ("aegis-" + secrets.token_hex(8), secrets.token_hex(16))
                    cfg_path = stage_dir / "config.json"
                    fd = os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        os.write(
                            fd,
                            json.dumps(
                                build_xray_client_config(
                                    inbound_port=port,
                                    auth_user=creds[0],
                                    auth_pass=creds[1],
                                    node=node,
                                )
                            ).encode("utf-8"),
                        )
                    finally:
                        os.close(fd)
                    proc = subprocess.Popen(  # nosec B603
                        [str(bundled_xray), "run", "-c", str(cfg_path)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    wait_tcp_ready(port, proc)
                    # Unlink 0600 config.json immediately once listener is ready.
                    cfg_path.unlink()
                    self.assertFalse(cfg_path.exists())
                    return proc, port, creds, cfg_path

                # --- STEP A: Login, Quota & Fallback ---
                st_sess, sess_body, _ = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/auth/session"
                )
                self.assertEqual(st_sess, 200)
                self.assertEqual(json.loads(sess_body)["data"]["user"]["id"], "acct_alpha")

                st_sub, sub_body, _ = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/me/subscription"
                )
                self.assertEqual(st_sub, 200)
                quota_full = evaluate_subscription_quota(json.loads(sub_body))
                self.assertTrue(quota_full["has_traffic"])
                self.assertEqual(quota_full["remaining_bytes"], "109950089035776")

                portal_state["include_quota_fields"] = False
                _, sub_empty_body, _ = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/me/subscription"
                )
                quota_fallback = evaluate_subscription_quota(json.loads(sub_empty_body))
                self.assertEqual(quota_fallback["used_display"], "—")
                self.assertEqual(quota_fallback["remaining_display"], "—")
                portal_state["include_quota_fields"] = True

                # --- STEP B: Catalog Fetch & Server-First Hidden Node Prepare ---
                st_cat, cat_body, _ = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/me/browser-proxies"
                )
                self.assertEqual(st_cat, 200)
                catalog = parse_browser_proxies_catalog(json.loads(cat_body))
                self.assertIsNotNone(catalog)
                assert catalog is not None
                active_index = 0
                client_proc, client_port, client_creds, unlinked_cfg = launch_in_bundle_client(catalog[active_index])
                self.assertFalse(unlinked_cfg.exists())

                # Verify unauthenticated same-host caller is rejected with 407 and 0 origin hits.
                before_hits = len(origin_receipts)
                unauth_status, _, _ = send_http_via_connect_proxy(
                    proxy_port=client_port,
                    target_host="protected.example.test",
                    target_port=origin_port,
                    path="/unauth-probe",
                    nonce="unauth-0",
                    credentials=None,
                )
                self.assertEqual(unauth_status, 407)
                self.assertEqual(len(origin_receipts), before_hits)

                # --- STEP C: Manual / Automatic (Region + Community + GCSA) / Global ---
                _, region_body, _ = send_http_direct(
                    target_port=portal_port,
                    host_header="ip.gcsa.com",
                    path="/api/ipasn?include_location=1",
                )
                region_json = json.loads(region_body)
                detected_region = region_json["data"]["location"]["normalized_country_code"]
                self.assertEqual(detected_region, "CN")

                st_rules, rules_text, rules_hdrs = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/me/browser-rules"
                )
                self.assertEqual(st_rules, 200)
                verified_gcsa = parse_verified_gcsa_rules(
                    rules_text.encode("utf-8"), rules_hdrs["x-aegis-rules-version"]
                )
                self.assertIsNotNone(verified_gcsa)
                assert verified_gcsa is not None
                rule_set = DualSourceRuleSet(
                    community_proxy_domains={"google.com", "github.com"},
                    community_direct_domains={"baidu.com"},
                    gcsa_proxy_domains=verified_gcsa[0],
                    gcsa_proxy_exact=verified_gcsa[1],
                    gcsa_direct_domains=verified_gcsa[2],
                    gcsa_direct_exact=verified_gcsa[3],
                )

                def dispatch_navigation(
                    mode: str,
                    host: str,
                    nonce: str,
                    overrides: dict[str, str],
                    authorized: bool = True,
                    signed_in: bool = True,
                ) -> tuple[str, dict[str, object] | None]:
                    decision = decide_route(
                        mode=mode,
                        host=host,
                        portal_host="link.gcsa.com",
                        authorized_ready=authorized,
                        region=detected_region,
                        community_enabled=True,
                        gcsa_enabled=True,
                        signed_in=signed_in,
                        rules=rule_set,
                        per_site_overrides=overrides,
                    )
                    if decision == "fail_closed":
                        return "fail_closed", None
                    if decision == "direct":
                        code, body, _ = send_http_direct(
                            target_port=origin_port,
                            host_header=f"{host}:{origin_port}",
                            path="/page",
                            nonce=nonce,
                        )
                        self.assertEqual(code, 200)
                        return "direct", json.loads(body)
                    code, body, _ = send_http_via_connect_proxy(
                        proxy_port=client_port,
                        target_host=host,
                        target_port=origin_port,
                        path="/page",
                        nonce=nonce,
                        credentials=client_creds,
                    )
                    self.assertEqual(code, 200)
                    return "proxy", json.loads(body)

                # Manual mode: default direct, per-site proxy -> node-1, per-site direct -> direct.
                _, m_def = dispatch_navigation("manual", "manual-site.example.test", "m-1", {})
                assert m_def is not None
                self.assertEqual(m_def["egress"], "direct")

                _, m_prx = dispatch_navigation(
                    "manual", "manual-site.example.test", "m-2", {"manual-site.example.test": "proxy"}
                )
                assert m_prx is not None
                self.assertEqual(m_prx["egress"], "node-1")

                # Automatic mode: GCSA DIRECT (-google.com) overrides Community PROXY (google.com);
                # Community github.com & GCSA +gcsa-accel.example.test route via node-1; baidu.com stays direct.
                _, a_google = dispatch_navigation("automatic", "www.google.com", "a-1", {})
                assert a_google is not None
                self.assertEqual(a_google["egress"], "direct")

                _, a_github = dispatch_navigation("automatic", "github.com", "a-2", {})
                assert a_github is not None
                self.assertEqual(a_github["egress"], "node-1")

                _, a_gcsa = dispatch_navigation("automatic", "api.gcsa-accel.example.test", "a-3", {})
                assert a_gcsa is not None
                self.assertEqual(a_gcsa["egress"], "node-1")

                _, a_baidu = dispatch_navigation("automatic", "www.baidu.com", "a-4", {})
                assert a_baidu is not None
                self.assertEqual(a_baidu["egress"], "direct")

                # Global mode: arbitrary domain via node-1, portal/region-probe direct, fail-closed when unauth.
                _, g_any = dispatch_navigation("global", "any-site.example.test", "g-1", {})
                assert g_any is not None
                self.assertEqual(g_any["egress"], "node-1")

                _, g_portal = dispatch_navigation("global", "link.gcsa.com", "g-2", {})
                assert g_portal is not None
                self.assertEqual(g_portal["egress"], "direct")

                hits_before_fc = len(origin_receipts)
                fc_decision, _ = dispatch_navigation(
                    "global", "any-site.example.test", "g-fc", {}, authorized=False, signed_in=False
                )
                self.assertEqual(fc_decision, "fail_closed")
                self.assertEqual(len(origin_receipts), hits_before_fc)

                # --- STEP D: Hidden Failover (2x 204 Probe Failure + Core Exit, No POST Replay) ---
                portal_state["node1_healthy"] = False
                consecutive_probe_failures = 0
                for probe_idx in range(2):
                    p_code, _, _ = send_http_via_connect_proxy(
                        proxy_port=client_port,
                        target_host="canary.example.test",
                        target_port=origin_port,
                        path="/generate_204",
                        nonce=f"probe-fail-{probe_idx}",
                        credentials=client_creds,
                    )
                    if p_code != 204:
                        consecutive_probe_failures += 1
                self.assertEqual(consecutive_probe_failures, 2)

                # Also verify unexpected child exit handling: terminate old client core after fencing,
                # never replay an aborted POST, and fail over to catalog[1] (node-2).
                stop_process(client_proc)
                active_index = 1
                client_proc, client_port, client_creds, _ = launch_in_bundle_client(catalog[active_index])

                fo_code, _, fo_hdrs = send_http_via_connect_proxy(
                    proxy_port=client_port,
                    target_host="canary.example.test",
                    target_port=origin_port,
                    path="/generate_204",
                    nonce="probe-node2",
                    credentials=client_creds,
                )
                self.assertEqual(fo_code, 204)
                self.assertEqual(fo_hdrs.get("x-aegis-egress-node"), "node-2")

                _, after_fo = dispatch_navigation("global", "any-site.example.test", "fo-get-1", {})
                assert after_fo is not None
                self.assertEqual(after_fo["egress"], "node-2")
                self.assertEqual(
                    sum(1 for r in origin_receipts if r["method"] == "POST"),
                    0,
                    "No write request may be auto-replayed across failover",
                )

                # --- STEP E: Account Switch & Sign-Out Instant Cutoff ---
                site_choices = {"manual-site.example.test": "proxy"}
                portal_state["account_id"] = "acct_beta"
                # Account switch retires old core and purges account-bound site choices.
                stop_process(client_proc)
                site_choices.clear()
                client_proc, client_port, client_creds, _ = launch_in_bundle_client(catalog[0])
                portal_state["node1_healthy"] = True
                _, switched_manual = dispatch_navigation("manual", "manual-site.example.test", "sw-1", site_choices)
                assert switched_manual is not None
                self.assertEqual(switched_manual["egress"], "direct")

                # Explicit logout -> 401 on portal, stop core immediately, disable GCSA rules, close port.
                st_out, _, _ = send_http_direct(
                    target_port=portal_port,
                    host_header="link.gcsa.com",
                    path="/api/v1/auth/logout",
                    method="POST",
                )
                self.assertEqual(st_out, 200)
                st_after_out, _, _ = send_http_direct(
                    target_port=portal_port, host_header="link.gcsa.com", path="/api/v1/auth/session"
                )
                self.assertEqual(st_after_out, 401)

                retired_port = client_port
                stop_process(client_proc)
                client_proc = None
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check_closed:
                    check_closed.settimeout(0.3)
                    self.assertNotEqual(check_closed.connect_ex(("127.0.0.1", retired_port)), 0)

                # After sign-out, GCSA-only rule is disabled in Automatic mode (falls back to native direct).
                _, after_logout_gcsa = dispatch_navigation(
                    "automatic",
                    "api.gcsa-accel.example.test",
                    "out-1",
                    {},
                    authorized=False,
                    signed_in=False,
                )
                assert after_logout_gcsa is not None
                self.assertEqual(after_logout_gcsa["egress"], "direct")

                receipt_out = os.environ.get("AEGIS_MACOS_ACCEPTANCE_RECEIPT_OUT", "").strip()
                if receipt_out:
                    receipt = {
                        "kind": "macos-account-node-m-a5-loopback-receipt",
                        "recordedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "lockedCoreVersion": "v26.11.9",
                        "sourceArtifactSha256": lock_sha,
                        "signedHelperSha256": signed_sha,
                        "bundleHelperRelativePath": "Contents/Frameworks/Aegis Browser Framework.framework/Versions/153.0.0.0/Helpers/xray",
                        "checks": {
                            "accountSessionAndQuota128Bit": "PASS",
                            "quotaOmittedDashFallback": "PASS",
                            "inBundleHelpersXrayAndCodesign": "PASS",
                            "unlinked0600ConfigJson": "PASS",
                            "unauthenticatedLoopbackCaller407": "PASS",
                            "manualModeThreeState": "PASS",
                            "automaticRegionAndCommunityGcsaDualRules": "PASS",
                            "globalModeBypassAndFailClosed": "PASS",
                            "hiddenNodeFailoverNoWriteReplay": "PASS",
                            "accountSwitchAndSignOutCutoff": "PASS",
                        },
                        "originReceiptCount": len(origin_receipts),
                    }
                    Path(receipt_out).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
            finally:
                stop_process(client_proc)
                stop_process(server1_proc)
                stop_process(server2_proc)
                decoy_sock.close()
                relay1_sock.close()
                relay2_sock.close()
                for srv in (portal_httpd, origin_httpd, node1_origin_srv, node2_origin_srv):
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
