#!/usr/bin/env python3
"""Serve ONLY the project dashboard on a local URL.

http://localhost:8790 (and the LAN IP for phones on the same wifi).
Serves the single dashboard file for every path — never the data dir.
"""
from __future__ import annotations

import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "data" / "project-dashboard.html"
PORT = 8790


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        page = (PAGE.with_name("project-flow.html")
                if self.path.startswith("/flow") else PAGE)
        try:
            body = page.read_bytes()
        except OSError:
            self.send_error(503, "dashboard not generated yet")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # quiet
        pass


if __name__ == "__main__":
    with http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as s:
        print(f"dashboard at http://localhost:{PORT}", flush=True)
        s.serve_forever()
