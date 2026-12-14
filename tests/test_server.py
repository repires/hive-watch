"""Integration tests for the HTTP server, API endpoints, and auth enforcement."""

from __future__ import annotations

import gzip
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from app.config import Config
from app.server import make_handler


class _FakeCollector:
    def get_snapshot(self, force: bool = False) -> dict:
        return {
            "title": "Hive Watch Test",
            "generated_at": "2026-12-14T03:00:00Z",
            "collect_ms": 12,
            "poll_interval_seconds": 15,
            "summary": {
                "relays_total": 1,
                "working": 1,
                "waiting": 0,
                "idle": 0,
                "error": 0,
                "subagents": 0,
                "hives_total": 1,
                "hives_healthy": 1,
                "prs_open": 0,
                "prs_total": 0,
            },
            "ninerouter": {"healthy": True, "status": "ok", "latency_ms": 5, "telemetry": {"models": []}},
            "relays": [],
            "hives": [],
            "tasks": {"successes": [], "failures": []},
            "prs": {"items": [], "groups": {}, "error": None, "author": ""},
        }


class TestServer(unittest.TestCase):
    def _start(self, cfg: Config) -> tuple[ThreadingHTTPServer, str]:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, _FakeCollector()))  # type: ignore[arg-type]
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"http://127.0.0.1:{port}"

    def test_endpoints_and_headers(self) -> None:
        srv, base = self._start(Config())
        try:
            with urllib.request.urlopen(f"{base}/api/health", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["X-Frame-Options"], "DENY")
                self.assertEqual(json.loads(r.read())["status"], "ok")

            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                data = json.loads(r.read())
                self.assertEqual(data["summary"]["relays_total"], 1)

            with urllib.request.urlopen(f"{base}/", timeout=3) as r:
                self.assertEqual(r.status, 200)
                html = r.read().decode()
                self.assertIn("Hive Watch", html)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_snapshot_etag_304_and_gzip(self) -> None:
        srv, base = self._start(Config())
        try:
            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=3) as r:
                etag = r.headers["ETag"]
                r.read()
            req = urllib.request.Request(f"{base}/api/snapshot", headers={"If-None-Match": etag})
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    self.assertEqual(r.status, 304)
                    self.assertEqual(r.read(), b"")
            except urllib.error.HTTPError as e:  # urllib raises on 304; browsers don't
                self.assertEqual(e.code, 304)
                self.assertEqual(e.read(), b"")
            req = urllib.request.Request(f"{base}/api/snapshot", headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=3) as r:
                self.assertEqual(r.headers["Content-Encoding"], "gzip")
                self.assertEqual(json.loads(gzip.decompress(r.read()))["summary"]["relays_total"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_conditional_and_gzip_negotiation(self) -> None:
        srv, base = self._start(Config(require_cf_access=True, cf_access_allowed_emails=["me@example.com"]))
        try:
            auth = {
                "Cf-Access-Jwt-Assertion": "test.jwt.token",
                "Cf-Access-Authenticated-User-Email": "me@example.com",
            }
            req = urllib.request.Request(f"{base}/api/snapshot", headers=auth)
            with urllib.request.urlopen(req, timeout=3) as r:
                etag = r.headers["ETag"]
                r.read()
            # Same ETag but unauthenticated must be 401, never 304.
            req = urllib.request.Request(f"{base}/api/snapshot", headers={"If-None-Match": etag})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 401)
            # gzip;q=0 explicitly refuses gzip.
            req = urllib.request.Request(
                f"{base}/api/snapshot", headers={**auth, "Accept-Encoding": "gzip;q=0"}
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                self.assertIsNone(r.headers["Content-Encoding"])
                r.read()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cf_access_blocks_unauthenticated_snapshot(self) -> None:
        srv, base = self._start(Config(require_cf_access=True, cf_access_allowed_emails=["me@example.com"]))
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/snapshot", timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            req = urllib.request.Request(
                f"{base}/api/snapshot",
                headers={
                    "Cf-Access-Jwt-Assertion": "test.jwt.token",
                    "Cf-Access-Authenticated-User-Email": "me@example.com",
                },
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                self.assertEqual(r.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
