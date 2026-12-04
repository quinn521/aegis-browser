#!/usr/bin/env python3
"""Run one simulator xcodebuild command against a temporary real Aegis account service."""
import argparse
import base64
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import secrets
import sqlite3
# Local tooling uses argument arrays with the shell disabled.
import subprocess  # nosec B404
import sys
from tempfile import TemporaryDirectory
import threading

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from private_alpha_nodes import read_private
from mock_tcp_nodes import read_routes
from services.access_account.server import create_server
from services.access_account.credentials import ManagedNode


class Redirect(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/v1/me/entitlement':
            self.send_response(302)
            self.send_header('Location', '/redirected')
            self.end_headers()
        else:
            if self.path == '/redirected':
                self.server.visits += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(str(self.server.visits).encode())


def run(command, node_files=(), verify_web=False, awg_file=None):
    awg = read_private(awg_file, 16384).decode() if awg_file else None
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip('=')
    nodes = read_routes(node_files) if node_files else [
        "vless://ca254b1c-ccc6-4a40-a931-16a08d7402a9@node.example:443"
        f"?security=reality&type=tcp&flow=xtls-rprx-vision&sni=example.com&pbk={key}&sid=0123456789abcdef&fp=chrome"
    ]
    now = 1800000000000
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'test.db'
        env = os.environ.copy()
        env['TEST_RUNNER_AEGIS_S1_FIXTURE_WEB'] = 'YES' if verify_web else 'NO'
        env['TEST_RUNNER_AEGIS_S1_FIXTURE_AWG_WEB'] = 'YES' if awg else 'NO'
        with closing(sqlite3.connect(path)) as db:
            db.executescript((ROOT / 'services/access_account/schema.sql').read_text())
            db.executescript((ROOT / 'services/access_account/tcp_routes.sql').read_text())
            db.executescript((ROOT / 'services/access_account/awg_routes.sql').read_text())
            for account, quota, up, down in [('A', 9007199254740997, 65539, 97), ('B', 1011, 1010, 17), ('C', 10000, 10, 20), ('D', 10000, 10, 20)]:
                expiry = now + (60_000 if (verify_web and account == 'C') or (awg and account == 'D') else 10_000)
                token = secrets.token_urlsafe(32)
                db.execute('INSERT INTO accounts VALUES (?)', (account,))
                db.execute('INSERT INTO sessions VALUES (?,?,?,NULL)', (sha256(token.encode()).digest(), account, expiry))
                db.execute('INSERT INTO plans VALUES (?,?,?,?,?,?)', (account, 'p', '1', now-10000, expiry, account))
                db.execute('INSERT INTO snapshots VALUES (?,?,?,?,?,?,NULL,?)', (account, '1', quota, up, down, expiry, now))
                if account == 'C':
                    db.executemany('INSERT INTO tcp_reality_nodes VALUES (?,?,?,?,?)', [
                        (sha256(token.encode()).digest(), account, '1', index, uri) for index, uri in enumerate(nodes)
                    ])
                    db.execute('UPDATE snapshots SET measured_at=? WHERE account_id=?', (now, account))
                if account == 'D' and awg:
                    db.execute('INSERT INTO awg_nodes VALUES (?,?,?,?)',
                               (sha256(token.encode()).digest(), account, '1', awg))
                    db.execute('UPDATE snapshots SET measured_at=? WHERE account_id=?', (now, account))
                env['TEST_RUNNER_AEGIS_S1_FIXTURE_' + account] = token
            db.commit()
        # Only C can issue a synthetic lease. No proxy listener or external traffic is started.
        node = ManagedNode('fixture-node', '127.0.0.1', 9443, admitted_clients=frozenset({'C'}))
        with create_server(path, clock_ms=lambda: now, managed_node=node) as server, ThreadingHTTPServer(('127.0.0.1', 0), Redirect) as redirect:
            redirect.visits = 0
            for service, key in [(server, 'ORIGIN'), (redirect, 'REDIRECT')]:
                threading.Thread(target=service.serve_forever, daemon=True).start()
                env['TEST_RUNNER_AEGIS_S1_FIXTURE_' + key] = 'http://127.0.0.1:' + str(service.server_port)
            try:
                # Operator-supplied local test command is passed as argv with the shell disabled.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                return subprocess.call(command, env=env)  # nosec B603
            finally:
                server.shutdown()
                redirect.shutdown()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node-file', action='append', default=[], help='local private node list for fixture account C')
    parser.add_argument('--awg-file', help='owner-only 3X-UI single-peer export for fixture account D')
    parser.add_argument('--verify-web', action='store_true', help='enable the operator WebKit HTTPS smoke test')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error('supply a test command')
    if args.verify_web and not args.node_file:
        parser.error('--verify-web requires an operator-supplied --node-file')
    sys.exit(run(args.command, args.node_file, args.verify_web, args.awg_file))
