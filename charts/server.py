"""Local web page for your charts.

    python3 -m charts                      # opens http://127.0.0.1:8766
    python3 -m charts --html charts.html   # or write one self-contained file

Binds to 127.0.0.1 only. Read-only: it never writes to the listens database.
"""

from __future__ import annotations

import argparse
import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .engine import build_charts

PAGE = Path(__file__).resolve().parent / "static" / "index.html"
DATA_SLOT = '<script id="data" type="application/json"></script>'


class Charts:
    """Charts JSON, rebuilt when the exporter or the ranker updates its database."""

    def __init__(self, listens: Path, meta: Path):
        self.listens, self.meta = listens, meta
        self._lock = threading.Lock()
        self._stamp = None
        self._body = b""

    def json(self) -> bytes:
        with self._lock:
            stamp = tuple(p.stat().st_mtime if p.exists() else None for p in (self.listens, self.meta))
            if stamp != self._stamp:
                data = build_charts(self.listens, self.meta)
                self._body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                self._stamp = stamp
            return self._body


def standalone(charts: Charts) -> str:
    """The page with its data inlined, so it opens without a server."""
    data = charts.json().decode().replace("<", "\\u003c")  # can't close the script tag
    page = PAGE.read_text(encoding="utf-8")
    if DATA_SLOT not in page:
        raise RuntimeError("index.html has no data slot")
    return page.replace(DATA_SLOT, DATA_SLOT.replace("></", f">{data}</"))


def make_handler(charts: Charts):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Charts/1.0"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            status, ctype = 200, "application/json; charset=utf-8"
            if path in ("/", "/index.html"):
                body, ctype = PAGE.read_bytes(), "text/html; charset=utf-8"
            elif path == "/api/charts":
                body = charts.json()
            else:
                status, body = 404, b'{"error":"Not found"}'
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(prog="python3 -m charts", description="Weekly charts from your listening history.")
    p.add_argument("--listens", type=Path, default=root / "data" / "listens.db",
                   help="exporter database (default: data/listens.db)")
    p.add_argument("--meta", type=Path, default=root / "data" / "album_meta.db",
                   help="the ranker's release-year cache, if present (default: data/album_meta.db)")
    p.add_argument("--html", type=Path, metavar="FILE",
                   help="write a self-contained page to FILE instead of starting the server")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = p.parse_args(argv)

    if not args.listens.exists():
        p.error(f"{args.listens} not found. Run listenbrainz_export.py first.")
    charts = Charts(args.listens, args.meta)
    if args.html:
        args.html.write_text(standalone(charts), encoding="utf-8")
        print(f"Wrote {args.html}")
        return 0

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(charts))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Open {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0
