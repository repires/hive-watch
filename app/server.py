"""Lightweight, zero-dependency HTTP server for Hive Watch."""

from __future__ import annotations

import gzip
import hashlib
import json
import mimetypes
import signal
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .collector import Collector
from .config import Config
from .security import SECURITY_HEADERS, check_request_auth

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def make_handler(config: Config, collector: Collector) -> type[BaseHTTPRequestHandler]:
    class HiveWatchHandler(BaseHTTPRequestHandler):
        server_version = "HiveWatch/1.0"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Concise structured stdout logging (no auth headers or secrets)
            sys.stdout.write(f"[hive-watch] {self.address_string()} {format % args}\n")
            sys.stdout.flush()

        def _send_common_headers(self, content_type: str, content_length: int, extra: dict[str, str] | None = None) -> None:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(content_length))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)

        def _send_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if status == 200 and self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self._send_common_headers("application/json; charset=utf-8", 0, {"ETag": etag, "Cache-Control": "no-store", "Vary": "Accept-Encoding"})
                self.end_headers()
                return
            headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
            if status == 200:
                headers["ETag"] = etag
            if extra:
                headers.update(extra)
            accept_gzip = False
            for part in (self.headers.get("Accept-Encoding") or "").split(","):
                token, _, params = part.partition(";")
                if token.strip().lower() != "gzip":
                    continue
                quality = 1.0
                for param in params.split(";"):
                    k, sep, v = param.partition("=")
                    if sep and k.strip().lower() == "q":
                        try:
                            quality = float(v.strip())
                        except ValueError:
                            quality = 0.0
                if quality > 0:
                    accept_gzip = True
                    break
            if accept_gzip and len(body) > 256:
                body = gzip.compress(body, mtime=0)
                headers["Content-Encoding"] = "gzip"
            self.send_response(status)
            self._send_common_headers("application/json; charset=utf-8", len(body), headers)
            self.end_headers()
            self.wfile.write(body)

        def _serve_static(self, rel_path: str) -> None:
            safe_rel = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / safe_rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            ctype = ctype or "application/octet-stream"
            if ctype.startswith(("text/", "application/javascript")):
                ctype = f"{ctype}; charset=utf-8"
            self.send_response(200)
            cache = "no-cache" if target.name == "index.html" else "public, max-age=300"
            self._send_common_headers(ctype, len(data), {"Cache-Control": cache})
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            allowed, status, message, extra = check_request_auth(self.headers, config, path)
            if not allowed:
                self._send_json(status, {"error": message}, extra=extra)
                return

            if path == "/api/health":
                self._send_json(200, {"status": "ok", "service": "hive-watch"})
                return

            if path == "/api/snapshot":
                qs = urllib.parse.parse_qs(parsed.query)
                force = qs.get("refresh", ["0"])[0] in ("1", "true")
                snap = collector.get_snapshot(force=force)
                self._send_json(200, snap)
                return

            if path in ("/", "/index.html", "/styles.css", "/app.js"):
                self._serve_static("index.html" if path == "/" else path)
                return

            self._send_json(404, {"error": "Not found"})

        def do_HEAD(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/health":
                self.send_response(200)
                self._send_common_headers("application/json; charset=utf-8", 0)
                self.end_headers()
                return
            self.send_response(405)
            self.end_headers()

    return HiveWatchHandler


def run_server() -> None:
    config = Config.from_env()
    collector = Collector(config)
    collector.start()

    httpd = ThreadingHTTPServer((config.host, config.port), make_handler(config, collector))

    def _shutdown(signum: int, _frame: Any) -> None:
        sys.stdout.write(f"[hive-watch] received signal {signum}, shutting down...\n")
        sys.stdout.flush()
        collector.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    import threading

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    sys.stdout.write(f"[hive-watch] listening on http://{config.host}:{config.port}\n")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    finally:
        collector.stop()
        httpd.server_close()


if __name__ == "__main__":
    run_server()
